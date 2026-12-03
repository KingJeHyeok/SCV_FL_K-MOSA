/* G2 DEV envelope. Byte offsets, never native structs; all scalar fields LE.
 * Legacy 16 bytes preserved. New fields do not overlap the model or its hash.
 * Shared by TCP/Fast DDS/Cyclone. No receiver schedule is accepted here. */
#ifndef FLCOMM_G2_ENVELOPE_H
#define FLCOMM_G2_ENVELOPE_H
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdio.h>
#include <openssl/sha.h>
#define G2_MODEL_B 13712u
#define G2_MASK_O 16u
#define G2_CID_O (G2_MASK_O + sizeof(uint32_t))
#define G2_SESSION_O (G2_CID_O + sizeof(uint32_t))
#define G2_HASH_O (G2_SESSION_O + SHA256_DIGEST_LENGTH)
#define G2_HDR_B (G2_HASH_O + SHA256_DIGEST_LENGTH)
#define G2_MSG_B (G2_HDR_B + G2_MODEL_B)
#define G2_GROUP_CID UINT32_MAX
#define G2_MAX_CLIENTS 30
static inline uint32_t g2_u32(const uint8_t *p) {
 return (uint32_t)p[0]|((uint32_t)p[1]<<8)|((uint32_t)p[2]<<16)|((uint32_t)p[3]<<24);
}
static inline void g2_put32(uint8_t *p,uint32_t x) { for(int i=0;i<4;i++) p[i]=(uint8_t)(x>>(8*i)); }
static inline void g2_hex(const uint8_t *b,size_t n,char *out) {
 const char *hex="0123456789abcdef"; for(size_t i=0;i<n;i++){out[2*i]=hex[b[i]>>4];out[2*i+1]=hex[b[i]&15];}out[2*n]=0;
}
typedef struct { uint32_t cid[G2_MAX_CLIENTS]; unsigned count; } g2_mapping;
/* File: one decimal cid per line IN BIT ORDER; preparation supplies sorted order
 * unless an explicit bijection was requested. No future recipients in this file. */
static inline int g2_load_mapping(const char *path,g2_mapping *m) {
 if(!path) return 0; FILE *f=fopen(path,"r"); if(!f)return 0;
 m->count=0; char line[128];
 while(fgets(line,sizeof line,f)) {
  unsigned long long c; char extra;
  if(sscanf(line,"%llu %c",&c,&extra)!=1 || c>=UINT32_MAX || m->count>=G2_MAX_CLIENTS){fclose(f);return 0;}
  for(unsigned j=0;j<m->count;j++) if(m->cid[j]==c){fclose(f);return 0;}
  m->cid[m->count++]=(uint32_t)c;
 }
 int ok=!ferror(f)&&m->count>0; fclose(f); return ok;
}
static inline int g2_bit(const g2_mapping *m,uint32_t cid) {
 for(unsigned j=0;j<m->count;j++)if(m->cid[j]==cid)return (int)j; return -1;
}
static inline uint32_t g2_domain(const g2_mapping *m){return (UINT32_C(1)<<m->count)-1;}
static inline int g2_pack(uint8_t *out,const uint8_t *model,size_t n,
 const uint8_t session[32],uint32_t event,uint32_t version,uint32_t mask,
 uint32_t cid,const uint8_t expected_hash[32]) {
 uint8_t hash[SHA256_DIGEST_LENGTH]; if(n!=G2_MODEL_B)return 0;
 SHA256(model,n,hash); if(memcmp(hash,expected_hash,32))return 0;
 memset(out,0,G2_HDR_B); out[0]=1; out[2]=out[3]=0xff;
 g2_put32(out+4,event);g2_put32(out+8,version);g2_put32(out+12,(uint32_t)n);
 g2_put32(out+G2_MASK_O,mask);g2_put32(out+G2_CID_O,cid);
 memcpy(out+G2_SESSION_O,session,32);memcpy(out+G2_HASH_O,hash,32);
 memcpy(out+G2_HDR_B,model,n);return 1;
}
/* Convert a canonical publication to one unicast replica; only target metadata
 * changes. Model, model SHA-256, version, session and event stay byte-identical. */
static inline int g2_unicast(uint8_t *b,const g2_mapping *m,uint32_t cid) {
 int bit=g2_bit(m,cid);if(bit<0||!(g2_u32(b+G2_MASK_O)&(UINT32_C(1)<<bit)))return 0;
 g2_put32(b+G2_MASK_O,UINT32_C(1)<<bit);g2_put32(b+G2_CID_O,cid);return 1;
}
/* Return apply=1, multicast discard=0, invalid=-1. NIC accounting is external
 * and MUST include even discard/error bytes. No ACK/END is emitted. */
static inline int g2_receive(const uint8_t *b,size_t n,const g2_mapping *m,
 uint32_t self,int multicast,const uint8_t session[32],const char **error) {
 *error="none";int bit=g2_bit(m,self);
 if(n!=G2_MSG_B||bit<0){*error="length_or_cid";return -1;}
 uint32_t mask=g2_u32(b+G2_MASK_O),cid=g2_u32(b+G2_CID_O);
 if(b[0]!=1||b[1]!=0||b[2]!=255||b[3]!=255||g2_u32(b+12)!=G2_MODEL_B||!mask||(mask&~g2_domain(m))){*error="envelope";return -1;}
 if(memcmp(b+G2_SESSION_O,session,32)){*error="session";return -1;}
 int intended=!!(mask&(UINT32_C(1)<<bit));
 if(!multicast&&(!intended||mask!=(UINT32_C(1)<<bit)||cid!=self)){*error="unintended_unicast";return -1;}
 if(multicast&&cid!=G2_GROUP_CID){*error="multicast_cid";return -1;}
 if(!intended)return 0; /* no model verification/cache application for discard */
 uint8_t hash[32];SHA256(b+G2_HDR_B,G2_MODEL_B,hash);
 if(memcmp(hash,b+G2_HASH_O,32)){*error="model_hash";return -1;}return 1;
}
static inline int g2_receive_log(const uint8_t *b,size_t n,const g2_mapping *m,
 uint32_t cid,int mc,const uint8_t session[32]) {
 const char *error;int r=g2_receive(b,n,m,cid,mc,session,&error);
 char sid[65],hash[65];g2_hex(session,32,sid);strcpy(hash,"not_computed");
 if(n==G2_MSG_B){g2_hex(b+G2_SESSION_O,32,sid);{uint8_t h[32];SHA256(b+G2_HDR_B,G2_MODEL_B,h);g2_hex(h,32,hash);}}
 printf("RX_G2 session_id=%s cid=%u event_id=%u version=%u length=%zu computed_hash=%s intended_mask=%08x decision=%s error=%s\n",sid,cid,n>=8?g2_u32(b+4):0,n>=12?g2_u32(b+8):0,n>=G2_HDR_B?n-G2_HDR_B:0,hash,n>=20?g2_u32(b+16):0,r>0?"apply":r==0?"discard":"error",error);fflush(stdout);return r;
}
#endif
