#include <gtest/gtest.h>

#include <array>
#include <vector>

#include "esphome/components/epaper_spi/image_store.h"
#include "esphome/components/split_buffer/split_buffer.h"

namespace esphome::epaper_spi::testing {

using Bytes = std::vector<uint8_t>;

/// Fills a split buffer with the given bytes, as the driver keeps its frame.
static void fill_frame(split_buffer::SplitBuffer &frame, const Bytes &bytes) {
  ASSERT_TRUE(frame.init(bytes.size()));
  frame.write(0, bytes.data(), bytes.size());
}

/// A frame that fits in the first segment is stored and read back as it was.
TEST(EPaperImageStore, FrameRoundTripsWithinTheFirstSegment) {
  std::array<uint8_t, 8> slow{};
  std::array<uint8_t, 8> fast{};
  ImageStore store(slow.data(), slow.size(), fast.data(), fast.size());
  const Bytes bytes{0x0F, 0xF0, 0x3C, 0xC3};

  split_buffer::SplitBuffer frame;
  fill_frame(frame, bytes);
  ASSERT_TRUE(store.put_frame(frame));
  Bytes out(bytes.size());
  ASSERT_TRUE(store.get(out.data(), out.size()));
  EXPECT_EQ(out, bytes);
  EXPECT_EQ(fast, (std::array<uint8_t, 8>{})) << "a frame that fits the first segment spilled into the second";
}

/// A frame too big for the first segment continues in the second and reads back whole.
TEST(EPaperImageStore, FrameSpansBothSegments) {
  std::array<uint8_t, 3> slow{};
  std::array<uint8_t, 4> fast{};
  ImageStore store(slow.data(), slow.size(), fast.data(), fast.size());
  const Bytes bytes{1, 2, 3, 4, 5, 6};

  split_buffer::SplitBuffer frame;
  fill_frame(frame, bytes);
  ASSERT_TRUE(store.put_frame(frame));
  EXPECT_EQ(slow, (std::array<uint8_t, 3>{1, 2, 3}));
  EXPECT_EQ(fast, (std::array<uint8_t, 4>{4, 5, 6, 0}));
  Bytes out(bytes.size());
  ASSERT_TRUE(store.get(out.data(), out.size()));
  EXPECT_EQ(out, bytes);
}

/// A write that starts in the first segment and ends in the second lands in both.
TEST(EPaperImageStore, PutCrossesTheSegmentBoundary) {
  std::array<uint8_t, 4> slow{};
  std::array<uint8_t, 4> fast{};
  ImageStore store(slow.data(), slow.size(), fast.data(), fast.size());
  const Bytes bytes{7, 8, 9};

  ASSERT_TRUE(store.put(3, bytes.data(), bytes.size()));
  EXPECT_EQ(slow, (std::array<uint8_t, 4>{0, 0, 0, 7}));
  EXPECT_EQ(fast, (std::array<uint8_t, 4>{8, 9, 0, 0}));
}

/// Nothing is written past the end, whether the store has a second segment or not.
TEST(EPaperImageStore, RefusesWhatDoesNotFit) {
  std::array<uint8_t, 4> slow{};
  ImageStore store(slow.data(), slow.size(), nullptr, 0);
  const Bytes bytes{1, 2, 3, 4, 5};

  split_buffer::SplitBuffer frame;
  fill_frame(frame, bytes);
  EXPECT_FALSE(store.put_frame(frame));
  EXPECT_FALSE(store.put(2, bytes.data(), 3));
  EXPECT_EQ(slow, (std::array<uint8_t, 4>{})) << "a write that does not fit changed the store";
  Bytes out(bytes.size());
  EXPECT_FALSE(store.get(out.data(), out.size()));
}

/// The hash covers both segments, so a damaged byte in either is noticed after the wake.
TEST(EPaperImageStore, HashNoticesDamageInEitherSegment) {
  std::array<uint8_t, 3> slow{};
  std::array<uint8_t, 3> fast{};
  ImageStore store(slow.data(), slow.size(), fast.data(), fast.size());
  split_buffer::SplitBuffer frame;
  fill_frame(frame, Bytes{1, 2, 3, 4, 5, 6});
  ASSERT_TRUE(store.put_frame(frame));
  const uint32_t saved = store.hash(6);

  EXPECT_EQ(store.hash(6), saved) << "the hash of an unchanged store changed";
  slow[1] ^= 0x01;
  EXPECT_NE(store.hash(6), saved) << "damage in the first segment was not noticed";
  slow[1] ^= 0x01;
  fast[2] ^= 0x80;
  EXPECT_NE(store.hash(6), saved) << "damage in the second segment was not noticed";
  fast[2] ^= 0x80;
  EXPECT_EQ(store.hash(6), saved);
}

/// A size read back from a damaged sleep state cannot make the hash read past the store.
TEST(EPaperImageStore, HashStopsAtTheEndOfTheStore) {
  std::array<uint8_t, 4> slow{1, 2, 3, 4};
  ImageStore store(slow.data(), slow.size(), nullptr, 0);

  EXPECT_EQ(store.hash(1000), store.hash(4));
}

}  // namespace esphome::epaper_spi::testing
