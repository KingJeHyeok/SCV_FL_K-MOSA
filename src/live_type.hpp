#pragma once

#include <cstdint>
#include <vector>
#include <fastcdr/Cdr.h>
#include <fastcdr/FastBuffer.h>
#include <fastdds/dds/topic/TopicDataType.hpp>
#include <fastdds/rtps/common/SerializedPayload.hpp>

namespace live {

namespace api = eprosima::fastdds::dds;
namespace rt = eprosima::fastdds::rtps;
constexpr uint32_t max_payload = 1u << 20;
constexpr uint8_t max_clients = 30;
constexpr uint32_t max_wire = max_payload + 16 + 8 * max_clients;
using Bytes = std::vector<uint8_t>;

// One variable-length byte sequence in XCDRv1. Small declarations and ACKs occupy
// their own size on the wire, even though the same type also carries model updates.
class WireType final : public api::TopicDataType {
public:
    WireType() {
        set_name("ScvLiveMessageV1");
        max_serialized_type_size = 8 + max_wire;
        is_compute_key_provided = false;
    }
    bool serialize(const void* const data, rt::SerializedPayload_t& payload,
                   api::DataRepresentationId_t) override {
        const auto& bytes = *static_cast<const Bytes*>(data);
        if (bytes.size() > max_wire || payload.max_size < 8 + bytes.size()) return false;
        try {
            eprosima::fastcdr::FastBuffer buffer(reinterpret_cast<char*>(payload.data), payload.max_size);
            eprosima::fastcdr::Cdr cdr(buffer, eprosima::fastcdr::Cdr::LITTLE_ENDIANNESS,
                    eprosima::fastcdr::CdrVersion::XCDRv1);
            cdr.serialize_encapsulation();
            cdr << static_cast<uint32_t>(bytes.size());
            cdr.serialize_array(bytes.data(), bytes.size());
            payload.length = static_cast<uint32_t>(cdr.get_serialized_data_length());
            payload.encapsulation = 0x0001;
            return true;
        } catch (...) { return false; }
    }
    bool deserialize(rt::SerializedPayload_t& payload, void* data) override {
        if (payload.length < 8 || payload.length > 8 + max_wire) return false;
        try {
            eprosima::fastcdr::FastBuffer buffer(reinterpret_cast<char*>(payload.data), payload.length);
            eprosima::fastcdr::Cdr cdr(buffer, eprosima::fastcdr::Cdr::LITTLE_ENDIANNESS,
                    eprosima::fastcdr::CdrVersion::XCDRv1);
            cdr.read_encapsulation();
            uint32_t size = 0;
            cdr >> size;
            // RTPS DATA submessages may carry up to three alignment bytes
            // after the CDR sequence. DATA_FRAG may expose the unpadded length.
            const uint32_t actual = payload.length - 8;
            if (size > max_wire || (actual != size && actual != ((size + 3u) & ~3u))) return false;
            auto& bytes = *static_cast<Bytes*>(data);
            bytes.resize(size);
            cdr.deserialize_array(bytes.data(), size);
            return true;
        } catch (...) { return false; }
    }
    uint32_t calculate_serialized_size(const void* const data, api::DataRepresentationId_t) override {
        auto n = static_cast<const Bytes*>(data)->size();
        return n <= max_wire ? static_cast<uint32_t>(8 + n) : 0;
    }
    void* create_data() override { return new Bytes; }
    void delete_data(void* data) override { delete static_cast<Bytes*>(data); }
    bool compute_key(rt::SerializedPayload_t&, rt::InstanceHandle_t&, bool) override { return false; }
    bool compute_key(const void* const, rt::InstanceHandle_t&, bool) override { return false; }
};

} // namespace live
