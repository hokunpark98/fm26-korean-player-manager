/*
 * Streaming little-endian uint32 index scanner for FM26 Player Manager.
 *
 * Copyright (c) 2026 FM26 Player Manager contributors
 * SPDX-License-Identifier: MIT
 *
 * The Python wrapper owns chunk carry and entry boundaries.  This function
 * scans every overlapping four-byte window in the supplied buffer, so no
 * alignment or unaligned-load assumptions are made.
 */

#include <stddef.h>
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define FM26_EXPORT __attribute__((visibility("default")))
#else
#define FM26_EXPORT
#endif

#define FM26_SCANNER_ABI_VERSION 1U
#define FM26_SCANNER_ERROR UINT64_MAX

FM26_EXPORT uint32_t fm26_uint32_scanner_abi_version(void) {
    return FM26_SCANNER_ABI_VERSION;
}

FM26_EXPORT uint64_t fm26_scan_le_u32_v1(
    const uint8_t *data,
    size_t data_size,
    size_t upper_bound,
    uint8_t *reservation_bitmap,
    size_t reservation_bitmap_size,
    uint32_t *occurrence_counts,
    size_t occurrence_count_size
) {
    size_t required_bitmap_size;
    size_t offset;
    uint64_t matched = 0;

    if (upper_bound > (size_t)UINT32_MAX + (size_t)1U) {
        return FM26_SCANNER_ERROR;
    }
    required_bitmap_size = (upper_bound / 8U) + ((upper_bound % 8U) != 0U);
    if ((data_size != 0U && data == NULL) ||
        reservation_bitmap == NULL ||
        reservation_bitmap_size < required_bitmap_size ||
        (occurrence_counts != NULL && occurrence_count_size < upper_bound)) {
        return FM26_SCANNER_ERROR;
    }
    if (data_size < 4U || upper_bound == 0U) {
        return 0U;
    }

    for (offset = 0U; offset <= data_size - 4U; ++offset) {
        uint32_t value =
            ((uint32_t)data[offset]) |
            ((uint32_t)data[offset + 1U] << 8U) |
            ((uint32_t)data[offset + 2U] << 16U) |
            ((uint32_t)data[offset + 3U] << 24U);
        if ((size_t)value >= upper_bound) {
            continue;
        }
        reservation_bitmap[value >> 3U] |= (uint8_t)(1U << (value & 7U));
        if (occurrence_counts != NULL && occurrence_counts[value] != UINT32_MAX) {
            occurrence_counts[value] += 1U;
        }
        matched += 1U;
    }
    return matched;
}
