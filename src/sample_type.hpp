#ifndef FLCOMM_G2_SAMPLE_TYPE_HPP
#define FLCOMM_G2_SAMPLE_TYPE_HPP
#include "envelope.h"
#include <vector>
#include <fastdds/dds/topic/TopicDataType.hpp>
#include <fastdds/rtps/common/SerializedPayload.hpp>
#include <fastcdr/Cdr.h>
#include <fastcdr/FastBuffer.h>
struct Sample { std::vector<uint8_t> bytes; };
/* Actual Fast DDS TopicDataType using installed Fast CDR. IDL generation remains
 * separately required; this adapter is NOT claimed as fastddsgen output. */
class SampleType : public eprosima::fastdds::dds::TopicDataType {
public:
 SampleType(){set_name("AppMsg");max_serialized_type_size=4+G2_MSG_B;is_compute_key_provided=false;}
 bool serialize(const void* const d,eprosima::fastdds::rtps::SerializedPayload_t& p,eprosima::fastdds::dds::DataRepresentationId_t) override {
  const auto& b=static_cast<const Sample*>(d)->bytes;if(b.size()!=G2_MSG_B||p.max_size<4+G2_MSG_B)return false;
  try {eprosima::fastcdr::FastBuffer buf((char*)p.data,p.max_size);
   eprosima::fastcdr::Cdr cdr(buf,eprosima::fastcdr::Cdr::LITTLE_ENDIANNESS,eprosima::fastcdr::CdrVersion::XCDRv1);
   cdr.serialize_encapsulation();cdr.serialize_array(b.data(),b.size());
   p.length=(uint32_t)cdr.get_serialized_data_length();p.encapsulation=0x0001;return true;
  }catch(...){return false;}
 }
 bool deserialize(eprosima::fastdds::rtps::SerializedPayload_t& p,void* d) override {
  if(p.length!=4+G2_MSG_B)return false;
  try {eprosima::fastcdr::FastBuffer buf((char*)p.data,p.length);
   eprosima::fastcdr::Cdr cdr(buf,eprosima::fastcdr::Cdr::LITTLE_ENDIANNESS,eprosima::fastcdr::CdrVersion::XCDRv1);
   cdr.read_encapsulation();auto& b=static_cast<Sample*>(d)->bytes;b.resize(G2_MSG_B);cdr.deserialize_array(b.data(),b.size());return true;
  }catch(...){return false;}
 }
 uint32_t calculate_serialized_size(const void* const d,eprosima::fastdds::dds::DataRepresentationId_t) override {
  return static_cast<const Sample*>(d)->bytes.size()==G2_MSG_B?4+G2_MSG_B:0;
 }
 void* create_data() override{return new Sample();} void delete_data(void* d) override{delete static_cast<Sample*>(d);}
 bool compute_key(eprosima::fastdds::rtps::SerializedPayload_t&,eprosima::fastdds::rtps::InstanceHandle_t&,bool) override{return false;}
 bool compute_key(const void* const,eprosima::fastdds::rtps::InstanceHandle_t&,bool) override{return false;}
};
#endif
