#include "live_type.hpp"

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
#include <fcntl.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <poll.h>
#include <signal.h>
#include <unistd.h>
#include <algorithm>
#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstring>
#include <deque>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <stdexcept>
#include <thread>

using namespace std::chrono_literals;
namespace live {

using Clock = std::chrono::steady_clock;
enum Kind : uint8_t { Ready=0, ControlDown=1, Model=2, ControlUp=3, Update=4, Close=255 };
constexpr uint8_t all = 255;

void require(bool ok, const std::string& message) {
    if (!ok) throw std::runtime_error(message);
}

struct Options {
    bool server, mc;
    int n, cid;
    std::string ip;
    int domain;
    std::string session;
    std::string topic_prefix;
};

int integer(const char* input) {
    int value;
    auto end = input + std::strlen(input);
    auto r = std::from_chars(input, end, value);
    require(r.ec == std::errc{} && r.ptr == end, "invalid integer");
    return value;
}

Options options(int argc, char** argv) {
    require(argc == 8, "usage: live_bridge server|client unicast|multicast N CID IPv4 DOMAIN SESSION");
    std::string role = argv[1], mode = argv[2];
    require(role == "server" || role == "client", "invalid role");
    require(mode == "unicast" || mode == "multicast", "invalid mode");
    Options o{role=="server", mode=="multicast", integer(argv[3]), integer(argv[4]),
              argv[5], integer(argv[6]), argv[7], {}};
    require(o.n >= 1 && o.n <= max_clients, "N must be in 1..30");
    require(o.server ? o.cid == -1 : o.cid >= 0 && o.cid < o.n, "invalid CID");
    require(o.domain >= 0 && o.domain <= 230, "invalid domain");
    require(!o.session.empty() && o.session.size() <= 64 && o.session.find_first_not_of(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-") == o.session.npos, "invalid session");
    in_addr addr{};
    require(inet_pton(AF_INET, o.ip.c_str(), &addr) == 1, "invalid IPv4 address");
    ifaddrs* interfaces = nullptr;
    require(getifaddrs(&interfaces) == 0, "cannot enumerate interfaces");
    std::unique_ptr<ifaddrs, decltype(&freeifaddrs)> free_list(interfaces, freeifaddrs);
    bool local = false;
    for (auto* it=interfaces; it; it=it->ifa_next)
        if ((it->ifa_flags & IFF_UP) && it->ifa_addr && it->ifa_addr->sa_family == AF_INET &&
                reinterpret_cast<sockaddr_in*>(it->ifa_addr)->sin_addr.s_addr == addr.s_addr) local = true;
    require(local, "IPv4 is not assigned to an active local interface");
    o.topic_prefix = "ScvLiveV1_" + o.session + "_" + mode + "_" + std::to_string(o.n) + "_";
    return o;
}

uint32_t u32(const uint8_t* p) {
    uint32_t v; std::memcpy(&v, p, 4); return ntohl(v);
}
void append32(Bytes& b, uint32_t value) {
    auto v = htonl(value);
    auto first = reinterpret_cast<const uint8_t*>(&v);
    b.insert(b.end(), first, first+4);
}
uint64_t u64(const uint8_t* p) { return (static_cast<uint64_t>(u32(p))<<32) | u32(p+4); }
void append64(Bytes& b, uint64_t v) { append32(b, v>>32); append32(b, static_cast<uint32_t>(v)); }
uint32_t mask(int cid) { return UINT32_C(1) << cid; }

Bytes ipc(uint8_t kind, uint8_t cid, const uint8_t* payload, size_t n) {
    Bytes b;
    b.reserve(6+n);
    append32(b, static_cast<uint32_t>(2+n));
    b.push_back(kind);
    b.push_back(cid);
    if (n) b.insert(b.end(), payload, payload+n);
    return b;
}

struct Reader { api::DataReader* endpoint; int cid; bool model; };
struct Writer { api::DataWriter* endpoint; int matches; };
struct Counters {
    uint64_t model_requests=0, model_writes=0, model_applied=0, model_discarded=0;
    uint64_t control_writes=0, update_writes=0, controls_received=0, updates_received=0;
};

template<typename Q> void endpoint_qos(Q& q, bool mc) {
    q.reliability().kind = api::RELIABLE_RELIABILITY_QOS;
    q.reliability().max_blocking_time = api::Duration_t(10,0);
    q.durability().kind = api::VOLATILE_DURABILITY_QOS;
    q.history().kind = api::KEEP_ALL_HISTORY_QOS;
    q.data_sharing().off();
    q.endpoint().history_memory_policy = rt::DYNAMIC_RESERVE_MEMORY_MODE;
    if (mc) {
        rt::Locator_t loc;
        loc.kind = LOCATOR_KIND_UDPv4;
        loc.port = 7500;
        rt::IPLocator::setIPv4(loc, "239.255.77.1");
        q.endpoint().multicast_locator_list.push_back(loc);
    }
}

class Bridge {
    const Options& o;
    const int output_fd;
    api::TypeSupport type{new WireType};
    api::DomainParticipant* dp = nullptr;
    api::Publisher* pub = nullptr;
    api::Subscriber* sub = nullptr;
    std::vector<Reader> readers;
    std::vector<Writer> writers;
    std::vector<api::DataWriter*> control, model;
    api::DataWriter* up = nullptr;
    std::vector<uint64_t> next_tx, next_rx;
    struct Ordered { uint64_t multicast_dependency; Bytes frame; };
    std::vector<std::map<uint64_t,Ordered>> pending;
    uint64_t multicast_sent = 0, multicast_seen = 0;
    size_t pending_bytes = 0;
    size_t output_bytes = 0;
    size_t output_pos = 0;
    std::deque<Bytes> output;
    Bytes input;
    bool closing = false;
    Counters count;
    static constexpr size_t max_backlog = 64u << 20;

    api::Topic* topic(const std::string& suffix) {
        auto* t = dp->create_topic(o.topic_prefix+suffix,type.get_type_name(),api::TOPIC_QOS_DEFAULT);
        require(t, "cannot create topic "+suffix);
        return t;
    }
    api::DataWriter* write_endpoint(const std::string& name, bool mc=false) {
        auto qos=api::DATAWRITER_QOS_DEFAULT;
        endpoint_qos(qos,mc);
        qos.publish_mode().kind=api::SYNCHRONOUS_PUBLISH_MODE;
        auto* w=pub->create_datawriter(topic(name),qos);
        require(w,"cannot create writer "+name);
        writers.push_back({w,mc?o.n:1});
        return w;
    }
    void read_endpoint(const std::string& name, int cid, bool is_model) {
        auto qos=api::DATAREADER_QOS_DEFAULT;
        endpoint_qos(qos,is_model && o.mc);
        auto* r=sub->create_datareader(topic(name),qos);
        require(r,"cannot create reader "+name);
        readers.push_back({r,cid,is_model});
    }
    void enqueue(Bytes b) {
        require(b.size() + output_bytes <= max_backlog, "Python output backlog exceeded");
        output_bytes+=b.size();
        output.push_back(std::move(b));
    }
    void release(int slot) {
        auto& next = next_rx[slot];
        auto& hold = pending[slot];
        for (;;) {
            const auto it = hold.find(next);
            if (it == hold.end() || it->second.multicast_dependency > multicast_seen) break;
            pending_bytes -= it->second.frame.size();
            enqueue(std::move(it->second.frame));
            hold.erase(it);
            ++next;
        }
    }
    void deliver(const Reader& reader, const Bytes& b) {
        require(b.size()>=24 && b[0]==1 && b[1]>=ControlDown && b[1]<=Update && b[3]==o.n, "invalid DDS envelope");
        const uint8_t kind=b[1], cid=b[2];
        const bool broadcast=cid==all;
        require(broadcast ? kind==Model && o.mc : cid<o.n, "invalid DDS destination");
        const uint32_t target_mask = broadcast ? mask(o.n)-1 : mask(cid);
        require(u32(b.data()+4)==target_mask, "recipient mask mismatch");
        const uint64_t dependency = u64(b.data()+8);
        size_t header=16+8*(broadcast?o.n:1);
        require(header<=b.size() && b.size()-header<=max_payload,"invalid DDS payload length");
        if (!o.mc || o.server) require(dependency==0,"unexpected multicast dependency");
        if (o.server) {
            require((kind==ControlUp || kind==Update) && cid==reader.cid,"invalid uplink topic or sender");
        } else {
            require(reader.model ? kind==Model : kind==ControlDown,"unexpected downlink topic");
            if (o.mc && kind==Model) {
                require(dependency==multicast_seen+1,"multicast model missing or out of order");
                multicast_seen=dependency;
            }
            if (!(target_mask & mask(o.cid))) {
                require(o.mc && kind==Model,"misdirected unicast");
                ++count.model_discarded;
                release(o.cid);
                return;
            }
        }
        int slot=o.server ? reader.cid : o.cid;
        uint64_t sequence=u64(b.data()+16+8*(broadcast?slot:0));
        auto& next=next_rx[slot];
        auto& hold=pending[slot];
        require(sequence>=next && !hold.count(sequence),"duplicate DDS application sequence");
        if(kind==Model) ++count.model_applied;
        else if(kind==Update) ++count.updates_received;
        else ++count.controls_received;
        Bytes frame=ipc(kind,slot,b.data()+header,b.size()-header);
        // Control and model have different DDS writers. Release their samples in the
        // origin's per-client order even if network repairs reorder those two streams.
        // The watermark also orders final control/STOP after any earlier multicast
        // publications this board must observe and discard for other recipients.
        pending_bytes+=frame.size();
        require(pending_bytes<=max_backlog,"out-of-order DDS backlog exceeded");
        hold.emplace(sequence,Ordered{dependency,std::move(frame)});
        release(slot);
    }

    void dds_write(api::DataWriter* w, uint8_t kind, uint8_t cid, const uint8_t* data, size_t n) {
        const bool broadcast=cid==all;
        Bytes b;
        b.reserve(16+8*(broadcast?o.n:1)+n);
        b.insert(b.end(),{1,kind,cid,static_cast<uint8_t>(o.n)});
        append32(b,broadcast ? mask(o.n)-1 : mask(cid));
        if (o.mc && kind==Model) ++multicast_sent;
        append64(b, multicast_sent);
        if(broadcast) {
            for(auto& seq:next_tx) append64(b,seq++);
        } else append64(b,next_tx[cid]++);
        b.insert(b.end(),data,data+n);
        require(w->write(&b)==api::RETCODE_OK,"DDS write failed");
        if(kind==Model) ++count.model_writes;
        else if(kind==Update) ++count.update_writes;
        else ++count.control_writes;
    }
    void send(const uint8_t* p,size_t size) {
        uint8_t kind=p[0], cid=p[1];
        if(kind==Close) {
            require(cid==all && size==2,"invalid close frame");
            closing=true;
            return;
        }
        bool broadcast=(kind==Model && cid==all);
        require(cid<o.n || broadcast,"invalid IPC destination");
        if(!o.server) {
            require(cid==o.cid && (kind==ControlUp || kind==Update),"invalid uplink IPC message");
            dds_write(up,kind,cid,p+2,size-2);
        } else if(kind==ControlDown) {
            dds_write(control[cid],kind,cid,p+2,size-2);
        } else {
            require(kind==Model,"invalid downlink IPC message");
            ++count.model_requests;
            if(broadcast && !o.mc) {
                for(int i=0;i<o.n;++i) dds_write(model[i],kind,i,p+2,size-2);
            } else dds_write(model[o.mc?0:cid],kind,cid,p+2,size-2);
        }
    }
    void read_ipc() {
        std::array<uint8_t,65536> chunk;
        ssize_t n=::read(STDIN_FILENO,chunk.data(),chunk.size());
        if(n<0 && (errno==EAGAIN || errno==EINTR)) return;
        require(n>=0,"cannot read Python pipe");
        if(n==0) {require(input.empty(),"truncated IPC frame");closing=true;return;}
        input.insert(input.end(),chunk.begin(),chunk.begin()+n);
        size_t pos=0;
        while(input.size()-pos>=4) {
            uint32_t length=u32(input.data()+pos);
            require(length>=2 && length<=max_payload+2,"invalid IPC frame length");
            if(input.size()-pos-4<length) break;
            send(input.data()+pos+4,length);
            pos+=4+length;
            if(closing) {require(pos==input.size(),"trailing data after close");break;}
        }
        input.erase(input.begin(),input.begin()+pos);
    }
    void flush() {
        while(!output.empty()) {
            auto& b=output.front();
            ssize_t n=::write(output_fd,b.data()+output_pos,b.size()-output_pos);
            if(n<0 && (errno==EINTR || errno==EAGAIN)) return;
            require(n>0,"cannot write Python pipe");
            output_pos+=n;
            output_bytes-=n;
            if(output_pos<b.size()) return;
            output.pop_front();
            output_pos=0;
        }
    }
    bool take() {
        bool received=false;
        for (const auto& reader:readers) {
            // Bound work per topic to avoid starving control messages or Python input.
            for(int i=0;i<32 && output_bytes<max_backlog/2;++i) {
                Bytes b;
                api::SampleInfo info;
                auto rc=reader.endpoint->take_next_sample(&b,&info);
                if(rc==api::RETCODE_NO_DATA) break;
                require(rc==api::RETCODE_OK,"DDS take failed");
                if(info.valid_data) {deliver(reader,b);received=true;}
            }
        }
        return received;
    }
public:
    Bridge(const Options& options, int fd):o(options),output_fd(fd),next_tx(o.n),next_rx(o.n),pending(o.n) {}
    ~Bridge() {
        if(dp) {
            dp->delete_contained_entities();
            api::DomainParticipantFactory::get_instance()->delete_participant(dp);
        }
    }
    void open() {
        auto* factory=api::DomainParticipantFactory::get_instance();
        eprosima::fastdds::LibrarySettings ls;
        factory->get_library_settings(ls);
        ls.intraprocess_delivery=eprosima::fastdds::INTRAPROCESS_OFF;
        require(factory->set_library_settings(ls)==api::RETCODE_OK,"cannot disable intraprocess delivery");
        auto qos=api::PARTICIPANT_QOS_DEFAULT;
        auto udp=std::make_shared<rt::UDPv4TransportDescriptor>();
        udp->interfaceWhiteList.push_back(o.ip);
        udp->maxMessageSize=1400;
        qos.transport().use_builtin_transports=false;
        qos.transport().user_transports.clear();
        qos.transport().user_transports.push_back(udp);
        qos.name(o.server?"LiveServer":("LiveClient"+std::to_string(o.cid)).c_str());
        dp=factory->create_participant(o.domain,qos);
        require(dp,"cannot create DDS participant");
        require(type.register_type(dp)==api::RETCODE_OK,"cannot register DDS type");
        pub=dp->create_publisher(api::PUBLISHER_QOS_DEFAULT);
        sub=dp->create_subscriber(api::SUBSCRIBER_QOS_DEFAULT);
        require(pub && sub,"cannot create publisher/subscriber");
        if(o.server) {
            for(int i=0;i<o.n;++i) {
                const auto suffix=std::to_string(i);
                control.push_back(write_endpoint("ctrl"+suffix));
                if(!o.mc) model.push_back(write_endpoint("model"+suffix));
                read_endpoint("up"+suffix,i,false);
            }
            if(o.mc) model.push_back(write_endpoint("modelAll",true));
        } else {
            const auto suffix=std::to_string(o.cid);
            up=write_endpoint("up"+suffix);
            read_endpoint("ctrl"+suffix,o.cid,false);
            read_endpoint(o.mc?"modelAll":"model"+suffix,o.cid,true);
        }
    }
    void run() {
        const auto deadline=Clock::now()+300s;
        for(;;) {
            bool ready=true;
            for(auto& w:writers) {
                api::PublicationMatchedStatus s;
                require(w.endpoint->get_publication_matched_status(s)==api::RETCODE_OK && s.total_count<=w.matches,"writer discovery mismatch");
                if(s.current_count!=w.matches) ready=false;
            }
            for(auto& r:readers) {
                api::SubscriptionMatchedStatus s;
                require(r.endpoint->get_subscription_matched_status(s)==api::RETCODE_OK && s.total_count<=1,"reader discovery mismatch");
                if(s.current_count!=1) ready=false;
            }
            if(ready) break;
            require(Clock::now()<deadline,"DDS discovery timeout");
            std::this_thread::sleep_for(10ms);
        }
        for(int fd:{STDIN_FILENO,output_fd}) {
            int flags=fcntl(fd,F_GETFL);
            require(flags>=0 && fcntl(fd,F_SETFL,flags|O_NONBLOCK)==0,"cannot configure IPC pipe");
        }
        enqueue(ipc(Ready,all,nullptr,0));
        while(!closing) {
            bool received=take();
            flush();
            pollfd fds[2]={{STDIN_FILENO,POLLIN,0},{output_fd,static_cast<short>(output.empty()?0:POLLOUT),0}};
            int rc=poll(fds,2,received?0:2);
            if(rc<0 && errno==EINTR) continue;
            require(rc>=0,"IPC poll failed");
            require(!(fds[1].revents & (POLLERR|POLLHUP|POLLNVAL)),"Python output pipe closed");
            if(fds[0].revents & (POLLIN|POLLHUP|POLLERR)) read_ipc();
        }
        const auto drain=Clock::now()+45s;
        for(auto& w:writers) {
            auto left=std::chrono::duration<double>(drain-Clock::now()).count();
            require(left>0 && w.endpoint->wait_for_acknowledgments(api::Duration_t(left))==api::RETCODE_OK,"DDS ACK timeout");
        }
        do {
            bool received=take();
            flush();
            if(!received && output.empty()) break;
            require(Clock::now()<drain,"IPC drain timeout");
            std::this_thread::sleep_for(1ms);
        } while(true);
        require(pending_bytes==0,"missing ordered DDS message at shutdown");
        std::cerr<<"BRIDGE_DONE role="<<(o.server?"server":"client")<<" cid="<<o.cid<<" session="<<o.session
                 <<" mode="<<(o.mc?"multicast":"unicast")<<" n_clients="<<o.n
                 <<" model_requests="<<count.model_requests<<" model_writes="<<count.model_writes
                 <<" model_applied="<<count.model_applied<<" model_discarded="<<count.model_discarded
                 <<" control_writes="<<count.control_writes<<" update_writes="<<count.update_writes
                 <<" controls_received="<<count.controls_received<<" updates_received="<<count.updates_received<<'\n';
    }
};

} // namespace live

int main(int argc,char** argv) {
    try {
        signal(SIGPIPE,SIG_IGN);
        auto options=live::options(argc,argv);
        // The middleware can print diagnostics to stdout. Reserve the original
        // pipe for binary IPC and route any ordinary stdio text to stderr.
        int ipc_fd=dup(STDOUT_FILENO);
        live::require(ipc_fd>=0 && dup2(STDERR_FILENO,STDOUT_FILENO)>=0,"cannot reserve IPC stream");
        live::Bridge bridge(options,ipc_fd);
        bridge.open();
        bridge.run();
        return 0;
    } catch(const std::exception& e) {
        std::cerr<<"BRIDGE_ERROR "<<e.what()<<'\n';
        return 1;
    }
}
