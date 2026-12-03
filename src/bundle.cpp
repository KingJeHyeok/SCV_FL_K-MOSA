#include "bundle.hpp"

#include <algorithm>
#include <charconv>
#include <fstream>
#include <stdexcept>
#include <string_view>

namespace fs = std::filesystem;

template<typename T>
static T number(const std::string& text) {
    T value{};
    auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    if (result.ec != std::errc{} || result.ptr != text.data() + text.size() || value < 0)
        throw std::runtime_error("invalid nonnegative integer: " + text);
    return value;
}

uint32_t unsigned_number(const std::string& text) {
    return number<uint32_t>(text);
}

static Digest parse_digest(const std::string& text) {
    Digest digest{};
    constexpr std::string_view hex = "0123456789abcdef";
    if (text.size() != digest.size() * 2) throw std::runtime_error("invalid SHA-256 length");
    for (size_t i = 0; i < digest.size(); ++i) {
        auto high = hex.find(text[2*i]);
        auto low = hex.find(text[2*i + 1]);
        if (high == hex.npos || low == hex.npos) throw std::runtime_error("invalid SHA-256 hex");
        digest[i] = static_cast<uint8_t>(16 * high + low);
    }
    return digest;
}

template<typename F>
static void read_csv(const fs::path& path, const std::string& header, F consume) {
    std::ifstream input(path);
    if (!input) throw std::runtime_error("cannot open " + path.string());
    std::string line;
    size_t lineno = 0;
    const size_t columns = 1 + std::count(header.begin(), header.end(), ',');
    while (std::getline(input, line)) {
        ++lineno;
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (lineno == 1) {
            if (line != header) throw std::runtime_error("incorrect CSV header in " + path.string());
            continue;
        }
        std::vector<std::string> fields;
        size_t start = 0;
        for (;;) {
            const auto sep = line.find(',', start);
            fields.push_back(line.substr(start, sep - start));
            if (sep == line.npos) break;
            start = sep + 1;
        }
        try {
            if (fields.size() != columns) throw std::runtime_error("wrong column count");
            consume(fields);
        } catch (const std::exception& e) {
            throw std::runtime_error(path.string() + ":" + std::to_string(lineno) + ": " + e.what());
        }
    }
    if (input.bad() || lineno < 2) throw std::runtime_error("empty or unreadable CSV: " + path.string());
}

Bundle load_bundle(const fs::path& directory, uint32_t clients, bool load_models) {
    std::ifstream population(directory/"clients.txt");
    std::string population_text, extra;
    if (!std::getline(population, population_text)) throw std::runtime_error("missing client count in clients.txt");
    if (!population_text.empty() && population_text.back() == '\r') population_text.pop_back();
    if (unsigned_number(population_text) != clients || std::getline(population, extra) || population.bad())
        throw std::runtime_error("clients.txt does not match the configured client population");
    Bundle bundle;
    read_csv(directory/"versions.csv", "v,sha256,nbytes", [&](const auto& f) {
        const auto version = unsigned_number(f[0]);
        Model model{parse_digest(f[1]), {}};
        if (unsigned_number(f[2]) != G2_MODEL_B) throw std::runtime_error("unsupported model length");
        if (load_models) {
            const auto path = directory/"models"/("w_v" + std::to_string(version) + ".f32");
            std::ifstream stream(path, std::ios::binary);
            model.bytes.resize(G2_MODEL_B);
            if (!stream.read(reinterpret_cast<char*>(model.bytes.data()), model.bytes.size()) ||
                    stream.peek() != std::char_traits<char>::eof() || stream.bad())
                throw std::runtime_error("model missing or wrong length: " + path.string());
            Digest actual{};
            SHA256(model.bytes.data(), model.bytes.size(), actual.data());
            if (actual != model.digest) throw std::runtime_error("model SHA-256 mismatch: " + path.string());
        }
        if (!bundle.models.emplace(version, std::move(model)).second)
            throw std::runtime_error("duplicate model version");
    });
    read_csv(directory/"events.csv", "event_id,offset_us,version,recipient", [&](const auto& f) {
        Event event{unsigned_number(f[0]), std::chrono::microseconds(number<int64_t>(f[1])),
                    unsigned_number(f[2]), unsigned_number(f[3])};
        if (event.recipient >= clients || bundle.models.count(event.version) == 0)
            throw std::runtime_error("unknown recipient or version");
        if (!bundle.events.empty() && (event.id <= bundle.events.back().id || event.offset < bundle.events.back().offset))
            throw std::runtime_error("events must have increasing IDs and nondecreasing offsets");
        bundle.events.push_back(event);
    });
    return bundle;
}
