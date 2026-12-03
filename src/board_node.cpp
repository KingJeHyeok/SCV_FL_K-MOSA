#include "bundle.hpp"
#include "sample_type.hpp"

#include <fastdds/LibrarySettings.hpp>
#include <fastdds/dds/domain/DomainParticipant.hpp>
#include <fastdds/dds/domain/DomainParticipantFactory.hpp>
#include <fastdds/dds/publisher/DataWriter.hpp>
#include <fastdds/dds/publisher/Publisher.hpp>
#include <fastdds/dds/subscriber/DataReader.hpp>
#include <fastdds/dds/subscriber/Subscriber.hpp>
#include <fastdds/dds/topic/TypeSupport.hpp>
#include <fastdds/rtps/transport/UDPv4TransportDescriptor.hpp>
#include <fastdds/utils/IPLocator.hpp>

#include <arpa/inet.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <algorithm>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <thread>

namespace dds_api = eprosima::fastdds::dds;
namespace rt = eprosima::fastdds::rtps;
using namespace std::chrono_literals;
using Clock = std::chrono::steady_clock;
constexpr auto discovery_timeout = 90s;
constexpr auto drain_timeout = 45s;

struct Config {
    bool server;
    bool multicast;
    uint32_t clients;
    uint32_t cid;
    std::string ip;
    uint32_t domain;
    Digest session_hash{};
    std::string prefix;
    std::string log_identity;
    std::filesystem::path bundle;
};

static void require(bool value, const std::string& error) {
    if (!value) throw std::runtime_error(error);
}

static void check_local_ip(const std::string& ip) {
    in_addr selected{};
    require(inet_pton(AF_INET, ip.c_str(), &selected) == 1, "invalid IPv4: " + ip);
    ifaddrs* interfaces = nullptr;
    require(getifaddrs(&interfaces) == 0, "cannot enumerate local IPv4 interfaces");
    std::unique_ptr<ifaddrs, decltype(&freeifaddrs)> cleanup(interfaces, freeifaddrs);
    for (auto* nic = interfaces; nic; nic = nic->ifa_next) {
        if ((nic->ifa_flags & IFF_UP) && nic->ifa_addr && nic->ifa_addr->sa_family == AF_INET &&
                reinterpret_cast<sockaddr_in*>(nic->ifa_addr)->sin_addr.s_addr == selected.s_addr)
            return;
    }
    throw std::runtime_error("IPv4 not on an active local interface: " + ip);
}

static Config parse(int argc, char** argv) {
    require(argc == 9, "usage: board_node server|client unicast|multicast N CID IPv4 DOMAIN SESSION BUNDLE");
    Config c{};
    const std::string role = argv[1], mode = argv[2], session = argv[7];
    require(role == "server" || role == "client", "invalid role");
    require(mode == "unicast" || mode == "multicast", "invalid transport");
    c.server = role == "server";
    c.multicast = mode == "multicast";
    c.clients = unsigned_number(argv[3]);
    require(c.clients > 0 && c.clients <= G2_MAX_CLIENTS, "N must be in 1..30");
    if (c.server) require(std::string(argv[4]) == "-1" || std::string(argv[4]) == "0", "server CID must be -1 or 0");
    else {
        c.cid = unsigned_number(argv[4]);
        require(c.cid < c.clients, "client CID outside 0..N-1");
    }
    c.ip = argv[5];
    check_local_ip(c.ip);
    c.domain = unsigned_number(argv[6]);
    require(c.domain <= 230, "domain outside 0..230");
    require(!session.empty() && session.size() <= 64 && session.find_first_not_of(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-") == session.npos,
            "session must be 1..64 letters, digits, underscores or hyphens");
    c.log_identity = " session=" + session + " mode=" + mode + " n_clients=" + std::to_string(c.clients)
                   + " domain=" + std::to_string(c.domain);
    SHA256(reinterpret_cast<const unsigned char*>(session.data()), session.size(), c.session_hash.data());
    char hex[65];
    g2_hex(c.session_hash.data(), c.session_hash.size(), hex);
    c.prefix = "BoardBench_" + std::string(hex) + "_" + mode + "_";
    c.bundle = argv[8];
    return c;
}

struct Participant {
    dds_api::DomainParticipant* dp = nullptr;
    dds_api::TypeSupport type{new SampleType};
    ~Participant() {
        if (dp) {
            dp->delete_contained_entities();
            dds_api::DomainParticipantFactory::get_instance()->delete_participant(dp);
        }
    }
};

static void configure(Participant& p, const Config& c) {
    auto* factory = dds_api::DomainParticipantFactory::get_instance();
    eprosima::fastdds::LibrarySettings settings;
    factory->get_library_settings(settings);
    settings.intraprocess_delivery = eprosima::fastdds::INTRAPROCESS_OFF;
    require(factory->set_library_settings(settings) == dds_api::RETCODE_OK, "cannot disable intraprocess delivery");
    auto udp = std::make_shared<rt::UDPv4TransportDescriptor>();
    udp->interfaceWhiteList.push_back(c.ip);
    udp->maxMessageSize = 1400;
    dds_api::DomainParticipantQos qos = dds_api::PARTICIPANT_QOS_DEFAULT;
    qos.transport().use_builtin_transports = false;
    qos.transport().user_transports.clear();
    qos.transport().user_transports.push_back(udp);
    qos.name(c.server ? "BoardServer" : ("BoardClient" + std::to_string(c.cid)).c_str());
    p.dp = factory->create_participant(c.domain, qos);
    require(p.dp, "participant creation failed");
    require(p.type.register_type(p.dp) == dds_api::RETCODE_OK, "type registration failed");
}

static dds_api::Topic* topic(Participant& p, const Config& c, uint32_t slot) {
    auto name = c.prefix + (c.multicast ? "DL_ALL" : "DL_" + std::to_string(slot));
    auto* t = p.dp->create_topic(name, p.type.get_type_name(), dds_api::TOPIC_QOS_DEFAULT);
    require(t, "topic creation failed: " + name);
    return t;
}

template<typename Q>
static void endpoint_qos(Q& qos, bool multicast) {
    qos.reliability().kind = dds_api::RELIABLE_RELIABILITY_QOS;
    qos.reliability().max_blocking_time = dds_api::Duration_t(10, 0);
    qos.durability().kind = dds_api::VOLATILE_DURABILITY_QOS;
    qos.history().kind = dds_api::KEEP_ALL_HISTORY_QOS;
    qos.endpoint().history_memory_policy = rt::DYNAMIC_RESERVE_MEMORY_MODE;
    qos.data_sharing().off();
    if (multicast) {
        rt::Locator_t locator;
        locator.kind = LOCATOR_KIND_UDPv4;
        locator.port = 7500;
        rt::IPLocator::setIPv4(locator, "239.255.77.1");
        qos.endpoint().multicast_locator_list.push_back(locator);
    }
}

static bool all_matched(const std::vector<dds_api::DataWriter*>& writers, int expected) {
    bool ready = true;
    for (auto* w : writers) {
        dds_api::PublicationMatchedStatus status;
        require(w->get_publication_matched_status(status) == dds_api::RETCODE_OK, "writer status failed");
        require(status.total_count <= expected, "unexpected extra or replacement reader");
        if (status.current_count != expected) ready = false;
    }
    return ready;
}

static void publish(Participant& p, const Config& c, const Bundle& b) {
    auto* pub = p.dp->create_publisher(dds_api::PUBLISHER_QOS_DEFAULT);
    require(pub, "publisher creation failed");
    dds_api::DataWriterQos qos = dds_api::DATAWRITER_QOS_DEFAULT;
    endpoint_qos(qos, c.multicast);
    qos.publish_mode().kind = dds_api::SYNCHRONOUS_PUBLISH_MODE;
    std::vector<dds_api::DataWriter*> writers;
    for (uint32_t i = 0; i < (c.multicast ? 1u : c.clients); ++i) {
        auto* writer = pub->create_datawriter(topic(p, c, i), qos);
        require(writer, "writer creation failed");
        writers.push_back(writer);
    }
    const auto expected = static_cast<int>(c.multicast ? c.clients : 1);
    const auto discovery_deadline = Clock::now() + discovery_timeout;
    while (!all_matched(writers, expected)) {
        require(Clock::now() < discovery_deadline, "discovery deadline waiting for readers");
        std::this_thread::sleep_for(10ms);
    }
    Sample sample;
    sample.bytes.resize(G2_MSG_B);
    const auto start = Clock::now();
    for (const auto& e : b.events) {
        std::this_thread::sleep_until(start + e.offset);
        require(all_matched(writers, expected), "reader left during replay");
        const auto& model = b.models.at(e.version);
        const uint32_t mask = UINT32_C(1) << e.recipient;
        require(g2_pack(sample.bytes.data(), model.bytes.data(), model.bytes.size(), c.session_hash.data(),
                e.id, e.version, mask, c.multicast ? G2_GROUP_CID : e.recipient, model.digest.data()), "cannot pack model");
        auto* w = writers[c.multicast ? 0 : e.recipient];
        require(w->write(&sample) == dds_api::RETCODE_OK, "DDS write failed");
        std::cout << "SEND event_id=" << e.id << " version=" << e.version << " recipient=" << e.recipient << '\n';
    }
    const auto ack_deadline = Clock::now() + drain_timeout;
    for (auto* writer : writers) {
        auto left = std::chrono::duration<double>(ack_deadline - Clock::now()).count();
        require(left > 0 && writer->wait_for_acknowledgments(dds_api::Duration_t(left)) == dds_api::RETCODE_OK,
                "reliable writer acknowledgment deadline");
    }
    require(all_matched(writers, expected), "reader left before final ACK check");
    std::cout << "DONE role=server sent=" << b.events.size() << c.log_identity << '\n';
}

static void receive(Participant& p, const Config& c, const Bundle& b) {
    auto* sub = p.dp->create_subscriber(dds_api::SUBSCRIBER_QOS_DEFAULT);
    require(sub, "subscriber creation failed");
    dds_api::DataReaderQos qos = dds_api::DATAREADER_QOS_DEFAULT;
    endpoint_qos(qos, c.multicast);
    auto* reader = sub->create_datareader(topic(p, c, c.cid), qos);
    require(reader, "reader creation failed");
    g2_mapping mapping{};
    mapping.count = c.clients;
    for (uint32_t i = 0; i < c.clients; ++i) mapping.cid[i] = i;
    std::vector<const Event*> expected;
    for (const auto& e : b.events)
        if (c.multicast || e.recipient == c.cid) expected.push_back(&e);

    const auto discovery_deadline = Clock::now() + discovery_timeout;
    // Other boards may join after this one. Include the server's discovery budget.
    const auto replay_deadline = discovery_deadline + discovery_timeout + b.events.back().offset + drain_timeout + 10s;
    size_t seen = 0, applied = 0;
    Sample sample;
    dds_api::SampleInfo info;
    for (;;) {
        require(Clock::now() < replay_deadline, "read or writer-disconnect deadline");
        // Inspect match state before taking: any samples already received before teardown
        // must be drained even if the writer was fast enough to unmatch between polls.
        dds_api::SubscriptionMatchedStatus status;
        require(reader->get_subscription_matched_status(status) == dds_api::RETCODE_OK, "reader status failed");
        require(status.total_count <= 1, "unexpected extra or replacement writer");
        auto rc = reader->take_next_sample(&sample, &info);
        if (rc == dds_api::RETCODE_NO_DATA) {
            if (status.total_count == 1 && status.current_count == 0) break;
            require(status.total_count || Clock::now() < discovery_deadline, "discovery deadline waiting for writer");
            std::this_thread::sleep_for(2ms);
            continue;
        }
        require(rc == dds_api::RETCODE_OK, "DDS take failed");
        if (!info.valid_data) continue;
        require(seen < expected.size(), "unexpected extra sample");
        const auto& e = *expected[seen];
        const auto* data = sample.bytes.data();
        const char* error = nullptr;
        int decision = g2_receive(data, sample.bytes.size(), &mapping, c.cid, c.multicast, c.session_hash.data(), &error);
        require(decision >= 0, std::string("invalid envelope: ") + error);
        require(g2_u32(data + 4) == e.id && g2_u32(data + 8) == e.version &&
                g2_u32(data + G2_MASK_O) == (UINT32_C(1) << e.recipient), "event/order/version/recipient mismatch");
        require(decision == static_cast<int>(e.recipient == c.cid), "incorrect recipient decision");
        std::string detail;
        if (decision) {
            // g2_receive recomputed SHA-256 over the received bytes and checked the envelope.
            // Bind that verified digest to the locally provisioned version registry as well.
            const auto& digest = b.models.at(e.version).digest;
            require(std::equal(digest.begin(), digest.end(), data + G2_HASH_O), "received digest differs from registry");
            char hex[65];
            g2_hex(digest.data(), digest.size(), hex);
            detail = " sha256=" + std::string(hex) + " nbytes=" + std::to_string(G2_MODEL_B);
            ++applied;
        }
        ++seen;
        std::cout << "RX event_id=" << e.id << " version=" << e.version << " cid=" << c.cid
                  << " decision=" << (decision ? "apply" : "discard") << detail << '\n';
    }
    require(seen == expected.size(), "missing samples: received " + std::to_string(seen) + " expected " + std::to_string(expected.size()));
    std::cout << "DONE role=client cid=" << c.cid << " received=" << seen << " applied=" << applied << " discarded=" << seen - applied << c.log_identity << '\n';
}

int main(int argc, char** argv) {
    try {
        const auto config = parse(argc, argv);
        const auto bundle = load_bundle(config.bundle, config.clients, config.server);
        const auto room = Clock::time_point::max() - Clock::now() - 3*discovery_timeout - 3*drain_timeout;
        require(bundle.events.back().offset < std::chrono::duration_cast<std::chrono::microseconds>(room), "offset exceeds clock range");
        Participant participant;
        configure(participant, config);
        if (config.server) publish(participant, config, bundle);
        else receive(participant, config, bundle);
        return 0;
    } catch (const std::exception& e) {
        std::cerr << "ERROR " << e.what() << '\n';
        return 1;
    }
}
