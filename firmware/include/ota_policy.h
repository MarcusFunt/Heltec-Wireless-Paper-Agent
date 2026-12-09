#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace paper {
namespace ota {

constexpr uint32_t NONCE_LIFETIME_MS = 60000;
constexpr uint8_t MAX_FAILED_PROOFS = 5;
constexpr uint32_t LOCKOUT_MS = 300000;
constexpr uint32_t PENDING_CONFIRM_TIMEOUT_MS = 300000;
constexpr int SEMVER_INVALID = 2;

struct NonceState {
  bool active;
  uint32_t issuedAt;
};

struct FailureState {
  uint8_t consecutive;
  bool locked;
};

struct Span {
  const char* data;
  size_t size;
};

inline bool asciiField(Span value) {
  if (!value.data || value.size == 0 || value.size > 0xffff) return false;
  for (size_t i = 0; i < value.size; ++i) {
    const uint8_t c = static_cast<uint8_t>(value.data[i]);
    if (c == 0 || c > 0x7f) return false;
  }
  return true;
}

inline bool appendField(Span value, uint8_t* output, size_t capacity, size_t& used) {
  if (!asciiField(value) || capacity - used < value.size + 2) return false;
  output[used++] = static_cast<uint8_t>(value.size >> 8);
  output[used++] = static_cast<uint8_t>(value.size);
  memcpy(output + used, value.data, value.size);
  used += value.size;
  return true;
}

inline bool numericIdentifier(const char* value, size_t size) {
  if (!size) return false;
  for (size_t i = 0; i < size; ++i) if (value[i] < '0' || value[i] > '9') return false;
  return true;
}

inline bool validTargetSemver(const char* value, size_t size) {
  if (!value || !size || size > 0xffff) return false;
  size_t at = 0;
  for (int field = 0; field < 3; ++field) {
    const size_t start = at;
    while (at < size && value[at] >= '0' && value[at] <= '9') ++at;
    if (at == start || (at - start > 1 && value[start] == '0')) return false;
    if (field < 2) {
      if (at >= size || value[at] != '.') return false;
      ++at;
    }
  }
  if (at == size) return true;
  if (value[at++] != '-' || at == size) return false;
  while (at < size) {
    const size_t start = at;
    while (at < size && value[at] != '.') {
      const char c = value[at];
      if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') ||
            (c >= 'a' && c <= 'z') || c == '-')) return false;
      ++at;
    }
    if (at == start) return false;
    const size_t idSize = at - start;
    if (numericIdentifier(value + start, idSize) && idSize > 1 && value[start] == '0') return false;
    if (at < size) ++at;
    if (at == size && value[size - 1] == '.') return false;
  }
  return true;
}

inline bool encodeCanonicalMessage(const uint8_t nonce[16], const uint8_t digest[32],
                                   const uint8_t mac[6], const char* model, size_t modelSize,
                                   const char* hardware, size_t hardwareSize,
                                   const char* semver, size_t semverSize,
                                   const char* layout, size_t layoutSize,
                                   uint8_t* output, size_t capacity, size_t& outputSize) {
  if (!nonce || !digest || !mac || !output || !validTargetSemver(semver, semverSize)) return false;
  const Span fields[] = {{model, modelSize}, {hardware, hardwareSize}, {semver, semverSize}, {layout, layoutSize}};
  for (const Span& field : fields) if (!asciiField(field)) return false;
  constexpr size_t prefixSize = 11 + 16 + 32 + 6;
  if (capacity < prefixSize) return false;
  static const uint8_t prefix[] = {'P','A','P','E','R','-','O','T','A',0,1};
  memcpy(output, prefix, sizeof(prefix));
  size_t used = sizeof(prefix);
  memcpy(output + used, nonce, 16); used += 16;
  memcpy(output + used, digest, 32); used += 32;
  memcpy(output + used, mac, 6); used += 6;
  for (const Span& field : fields) if (!appendField(field, output, capacity, used)) return false;
  outputSize = used;
  return true;
}

inline int compareNumeric(Span left, Span right) {
  if (left.size != right.size) return left.size < right.size ? -1 : 1;
  const int cmp = memcmp(left.data, right.data, left.size);
  return cmp < 0 ? -1 : (cmp > 0 ? 1 : 0);
}

inline bool coreSemver(const char* value, size_t size, Span core[3], Span& prerelease, bool& hasPrerelease) {
  if (!validTargetSemver(value, size)) return false;
  size_t at = 0;
  for (int field = 0; field < 3; ++field) {
    const size_t start = at;
    while (at < size && value[at] >= '0' && value[at] <= '9') ++at;
    core[field] = {value + start, at - start};
    if (field < 2) ++at;
  }
  hasPrerelease = at < size;
  prerelease = hasPrerelease ? Span{value + at + 1, size - at - 1} : Span{nullptr, 0};
  return true;
}

inline int comparePrerelease(Span left, Span right) {
  if (!left.size || !right.size) return left.size ? -1 : (right.size ? 1 : 0);
  size_t la = 0, ra = 0;
  while (la < left.size && ra < right.size) {
    size_t le = la, re = ra;
    while (le < left.size && left.data[le] != '.') ++le;
    while (re < right.size && right.data[re] != '.') ++re;
    Span li{left.data + la, le - la}, ri{right.data + ra, re - ra};
    const bool ln = numericIdentifier(li.data, li.size), rn = numericIdentifier(ri.data, ri.size);
    int cmp = 0;
    if (ln && rn) cmp = compareNumeric(li, ri);
    else if (ln != rn) cmp = ln ? -1 : 1;
    else {
      const size_t common = li.size < ri.size ? li.size : ri.size;
      cmp = memcmp(li.data, ri.data, common);
      if (!cmp && li.size != ri.size) cmp = li.size < ri.size ? -1 : 1;
      cmp = cmp < 0 ? -1 : (cmp > 0 ? 1 : 0);
    }
    if (cmp) return cmp;
    la = le < left.size ? le + 1 : le;
    ra = re < right.size ? re + 1 : re;
  }
  if (la == left.size && ra == right.size) return 0;
  return la == left.size ? -1 : 1;
}

inline int compareTargetSemver(const char* left, const char* right) {
  if (!left || !right) return SEMVER_INVALID;
  Span lc[3], rc[3], lp, rp;
  bool lpre = false, rpre = false;
  if (!coreSemver(left, strlen(left), lc, lp, lpre) || !coreSemver(right, strlen(right), rc, rp, rpre)) return SEMVER_INVALID;
  for (int i = 0; i < 3; ++i) {
    const int cmp = compareNumeric(lc[i], rc[i]);
    if (cmp) return cmp;
  }
  return comparePrerelease(lp, rp);
}

inline bool consumeNonce(NonceState& nonce, uint32_t now) {
  if (!nonce.active) return false;
  nonce.active = false;
  return static_cast<uint32_t>(now - nonce.issuedAt) < NONCE_LIFETIME_MS;
}

inline void recordFailedProof(FailureState& state) {
  if (state.consecutive < MAX_FAILED_PROOFS) ++state.consecutive;
  if (state.consecutive >= MAX_FAILED_PROOFS) state.locked = true;
}

inline void recordSuccessfulProof(FailureState& state) {
  state.consecutive = 0;
  state.locked = false;
}

inline bool bootHealthPassed(bool nvs, bool identity, bool layout, bool api, bool display, bool recoveryNetwork) {
  return nvs && identity && layout && api && display && recoveryNetwork;
}

}  // namespace ota
}  // namespace paper
