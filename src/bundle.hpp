#pragma once

#include "envelope.h"
#include <array>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <map>
#include <string>
#include <vector>

using Digest = std::array<uint8_t, SHA256_DIGEST_LENGTH>;

struct Model {
    Digest digest;
    std::vector<uint8_t> bytes; // Populated only by the server.
};

struct Event {
    uint32_t id;
    std::chrono::microseconds offset;
    uint32_t version;
    uint32_t recipient;
};

struct Bundle {
    std::vector<Event> events;
    std::map<uint32_t, Model> models;
};

uint32_t unsigned_number(const std::string& text);
Bundle load_bundle(const std::filesystem::path& directory, uint32_t clients, bool load_models);
