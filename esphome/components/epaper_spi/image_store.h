#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>

#include "esphome/components/split_buffer/split_buffer.h"
#include "esphome/core/helpers.h"

namespace esphome::epaper_spi {

/// Bytes kept in up to two memory segments, used as one span: the first segment, then the second. It holds the
/// frame in RTC memory across a deep sleep, where the slow and fast RTC segments are separate.
class ImageStore {
 public:
  constexpr ImageStore(uint8_t *first, size_t first_size, uint8_t *second, size_t second_size)
      : first_(first), first_size_(first_size), second_(second), second_size_(second_size) {}

  size_t size() const { return this->first_size_ + this->second_size_; }
  uint8_t *first() const { return this->first_; }
  size_t first_size() const { return this->first_size_; }
  uint8_t *second() const { return this->second_; }

  /// The segment a position lands in, and how many bytes are left in that segment from there
  uint8_t *region(size_t position, size_t &available) const {
    if (position < this->first_size_) {
      available = this->first_size_ - position;
      return this->first_ + position;
    }
    available = this->size() - position;
    return this->second_ + (position - this->first_size_);
  }

  /// Copies length bytes in at position, crossing into the second segment as needed; false if they do not fit
  bool put(size_t position, const uint8_t *data, size_t length) {
    if (position + length > this->size())
      return false;
    while (length != 0) {
      size_t available;
      uint8_t *dest = this->region(position, available);
      const size_t chunk = std::min(length, available);
      memcpy(dest, data, chunk);
      data += chunk;
      position += chunk;
      length -= chunk;
    }
    return true;
  }

  /// Copies length bytes out from the start of the store; false if the store is smaller
  bool get(uint8_t *out, size_t length) const {
    if (length > this->size())
      return false;
    for (size_t position = 0; position != length;) {
      size_t available;
      const uint8_t *region = this->region(position, available);
      const size_t chunk = std::min(length - position, available);
      memcpy(out + position, region, chunk);
      position += chunk;
    }
    return true;
  }

  /// Copies a whole frame in as it is; false if it does not fit
  bool put_frame(const split_buffer::SplitBuffer &frame) {
    if (frame.size() > this->size())
      return false;
    for (size_t index = 0; index != frame.size();) {
      size_t span;
      const uint8_t *data = frame.get_span(index, span);
      this->put(index, data, span);
      index += span;
    }
    return true;
  }

  /// FNV-1 hash of the first length bytes, to tell a damaged store from the one that was saved
  uint32_t hash(size_t length) const {
    length = std::min(length, this->size());
    uint32_t hash = FNV1_OFFSET_BASIS;
    for (size_t position = 0; position != length;) {
      size_t available;
      const uint8_t *region = this->region(position, available);
      const size_t chunk = std::min(length - position, available);
      for (size_t i = 0; i != chunk; i++)
        hash = fnv1_hash_extend(hash, region[i]);
      position += chunk;
    }
    return hash;
  }

 protected:
  uint8_t *first_;
  size_t first_size_;
  uint8_t *second_;
  size_t second_size_;
};

}  // namespace esphome::epaper_spi
