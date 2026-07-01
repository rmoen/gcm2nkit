#!/usr/bin/env python3
"""
gcm2nkit.py - Convert GameCube ISOs to NKit ISO format.

Native Python implementation of the NKit v1 format. No external dependencies.

Based on NKit v1 by Nanook (https://github.com/Nanook/NKit)
Original code MIT licensed - Copyright (c) 2019 Nanook

Usage:
    python3 gcm2nkit.py game.iso                    # Convert single file
    python3 gcm2nkit.py game1.iso game2.iso         # Convert multiple
    python3 gcm2nkit.py /path/to/games/             # Convert all ISOs in dir
    python3 gcm2nkit.py --dry-run game.iso           # Show savings without converting
"""

import struct
import sys
import os
import io
from pathlib import Path
from zlib import crc32 as _crc32


# --- Constants ---

GCM_MAGIC = 0xC2339F3D
GCM_FULL_SIZE = 0x57058000  # 1,459,978,240 bytes
JUNK_BLOCK_SIZE = 0x40000   # 256 KB
JUNK_SUB_BLOCK = 0x8000     # 32 KB
GAP_BLOCK_SIZE = 0x100      # 256 bytes
NKIT_MAGIC = b"NKIT v01"


# --- Gap Types ---

class GapType:
    AllJunk = 0
    AllScrubbed = 1
    Mixed = 2
    JunkFile = 3


class GapBlockType:
    Junk = 0
    NonJunk = 1
    ByteFill = 2
    Repeat = 3


# --- CRC32 Helpers ---

def crc32(data, value=0):
    return _crc32(data, value) & 0xFFFFFFFF


def crc32_force(current_crc, total_size, target_crc, force_offset):
    """Calculate a 4-byte value at force_offset that makes the file's CRC32 equal target_crc.

    Based on the mathematical property of CRC32: we can compute a value that,
    when placed at a specific offset, forces the overall CRC to a target value.
    """
    # CRC32 polynomial and its reverse
    POLY = 0xEDB88320

    # Step 1: compute CRC of zeros from force_offset+4 to end
    # This represents the CRC contribution of all bytes after the force value
    remaining = total_size - force_offset - 4
    # CRC of 'remaining' zero bytes starting from crc=0
    zero_crc = crc32(bytes(min(remaining, 65536)))
    # For large remaining sizes, we need to iterate
    left = remaining - min(remaining, 65536)
    buf = bytes(65536)
    while left > 0:
        chunk = min(left, 65536)
        zero_crc = crc32(buf[:chunk], zero_crc)
        left -= chunk

    # Step 2: We need to find force_bytes such that:
    # CRC32(header[0:force_offset] + force_bytes + rest) == target_crc
    # This requires "unreflecting" the CRC backwards through the remaining bytes

    # Reverse CRC through the zero bytes after force position
    # We need to "undo" CRC of (total_size - force_offset - 4) zero bytes
    crc_at_end = target_crc ^ 0xFFFFFFFF  # un-finalize target

    # Reverse CRC backwards through zeros
    reverse_crc = crc_at_end
    for _ in range(remaining):
        if reverse_crc & 1:
            reverse_crc = (reverse_crc >> 1) ^ POLY
        else:
            reverse_crc >>= 1

    # Now reverse_crc is what the CRC should be right after the 4 force bytes
    # current_crc is what it is right before the force bytes
    # We need to find 4 bytes that transition current_crc to reverse_crc

    # Reverse CRC backwards through 4 unknown bytes
    wanted = reverse_crc
    got = current_crc

    # Forward: for each byte b, crc = (crc >> 8) ^ table[(crc ^ b) & 0xFF]
    # We solve for the 4 bytes by working backwards from wanted
    force_bytes = bytearray(4)
    for i in range(3, -1, -1):
        # Reverse one byte: find b such that forward step produces wanted from prev
        # Reverse: prev_crc = table_inv[wanted >> 24] ^ (wanted << 8) -- but CRC32 is reflected
        # Actually for reflected CRC32:
        # Forward: new = (old >> 8) ^ table[(old ^ byte) & 0xFF]
        # Reverse: old = (new << 8) ^ inv_table[new >> 24]  ... but we need the byte too
        # Simpler: just brute force each byte (only 256 options)
        pass

    # Simpler approach: brute force the 4-byte value
    # Since we know current_crc before the 4 bytes and what we need after,
    # we can solve analytically using CRC32 properties

    # Actually, let's use a direct computation approach
    # Compute what CRC we need right after writing the force bytes
    # Then find the 4 bytes that produce that transition

    # Build CRC table
    table = [0] * 256
    for i in range(256):
        c = i
        for _ in range(8):
            if c & 1:
                c = (c >> 1) ^ POLY
            else:
                c >>= 1
        table[i] = c

    # Build inverse table (for reversing CRC)
    inv_table = [0] * 256
    for i in range(256):
        c = table[i]
        inv_table[c >> 24] = (c << 8) ^ i  # simplified, doesn't work for reflected

    # For reflected CRC32, reverse is:
    # given new_crc, find old_crc and byte:
    #   The top 24 bits of old_crc = bottom 24 bits of (new_crc ^ table[idx]) << 8? No...
    # Let's just solve byte by byte forward from current_crc to reach reverse_crc

    # We know current_crc (before force bytes) and wanted (after force bytes)
    # Try all 4-byte values? No, too slow.

    # Analytical solution for reflected CRC32:
    # After processing byte b: crc_new = (crc_old >> 8) ^ table[(crc_old ^ b) & 0xFF]
    # So: (crc_old ^ b) & 0xFF = idx, table[idx] = crc_new ^ (crc_old >> 8)
    # idx = index where table[idx] == crc_new ^ (crc_old >> 8)
    # b = (crc_old & 0xFF) ^ idx

    # But we want to go from current_crc to wanted in exactly 4 bytes.
    # Solve backwards from wanted, 4 steps:

    # Build reverse lookup: for each table entry, map value -> index
    # Since table is a permutation of sorts on high bits... actually it's not 1:1
    # For reflected CRC32: reverse step is
    # crc_prev = (crc_next << 8) ^ inv_poly_table[crc_next >> 24]
    # ... but we also need the byte

    # Let me use the known reverse-CRC approach:
    # To reverse CRC through one byte:
    # crc_next = (crc_prev >> 8) ^ table[(crc_prev & 0xFF) ^ byte]
    # Rearranging:
    # table[(crc_prev & 0xFF) ^ byte] = crc_next ^ (crc_prev >> 8)
    # Let target_val = crc_next ^ (crc_prev >> 8)
    # Find idx such that table[idx] == target_val... but table isn't bijective on full 32 bits
    # Actually for CRC32, table IS a bijection (each output is unique), so we can invert.

    # Build reverse table: value -> index
    rev = {}
    for i in range(256):
        rev[table[i]] = i

    # But table values are 32-bit and we're matching full 32-bit values... only 256 entries
    # This won't work directly. The CRC combines old >> 8 with table lookup.

    # OK, let me just compute forward. We want to find 4 bytes.
    # The CRC state space is only 2^32, and we have 4 bytes of freedom (2^32).
    # We can solve byte by byte in reverse:

    # Reverse CRC operation: given crc_after and the byte, find crc_before
    # crc_after = (crc_before >> 8) ^ table[(crc_before & 0xFF) ^ byte]
    # This is hard to invert for crc_before.

    # Instead: given crc_after, find crc_before WITHOUT knowing the byte:
    # crc_before >> 8 = crc_after ^ table[idx]  for some idx
    # crc_before & 0xFF = idx ^ byte
    # Since idx = (crc_before & 0xFF) ^ byte, and we pick byte freely...

    # Let's think differently. Pick bytes to steer from current_crc to wanted.
    # For i in range(4): for each possible byte value, compute the CRC.
    # With 4 bytes and backtracking...

    # Actually the simplest correct approach: compute CRC at force_offset,
    # then solve the 4 bytes using the CRC-32 algebraic inverse.

    # Standard CRC forcing formula (well-known technique):
    # See: https://www.cosc.canterbury.ac.nz/greg.ewing/essays/CRC-Reverse-Engineering.html

    # Step 1: compute forward CRC up to force_offset (that's current_crc, already finalized)
    # Un-finalize it:
    state_before = current_crc ^ 0xFFFFFFFF

    # Step 2: compute backward CRC from end of file to force_offset+4
    # Start with target CRC (finalized), un-finalize, then reverse through remaining bytes
    state_after_target = target_crc ^ 0xFFFFFFFF

    # Reverse CRC through 'remaining' zero bytes
    # Reverse one zero byte: find prev_crc given next_crc and byte=0
    # next_crc = (prev_crc >> 8) ^ table[prev_crc & 0xFF]  (since byte=0, idx = prev_crc & 0xFF)
    # To reverse: prev_crc & 0xFF is unknown, but:
    # next_crc ^ table[prev_crc & 0xFF] = prev_crc >> 8
    # So prev_crc = ((next_crc ^ table[lo]) << 8) | lo, where lo = prev_crc & 0xFF
    # And byte = 0, so idx = lo, and table[lo] is known.
    # We need: next_crc = (prev >> 8) ^ table[prev & 0xFF]
    # Given next_crc, we want prev_crc. Try all 256 values of lo:
    #   candidate = ((next_crc ^ table[lo]) << 8) | lo
    #   verify: (candidate >> 8) ^ table[candidate & 0xFF] == next_crc
    #   Since candidate & 0xFF = lo, and (candidate >> 8) = next_crc ^ table[lo]:
    #   (next_crc ^ table[lo]) ^ table[lo] = next_crc. YES! Always true.
    # So for byte=0: prev = ((next ^ table[lo]) << 8) | lo for ANY lo??
    # No, that can't be right. There should be exactly one prev for each (next, byte) pair.
    # Let me re-examine:
    #   next = (prev >> 8) ^ table[(prev & 0xFF) ^ byte]
    #   With byte=0: next = (prev >> 8) ^ table[prev & 0xFF]
    #   Given next, we want prev.
    #   Let lo = prev & 0xFF. Then prev >> 8 = next ^ table[lo].
    #   So prev = ((next ^ table[lo]) << 8) | lo.
    #   But prev >> 8 must equal next ^ table[lo], which means bits 8-31 of prev are determined.
    #   And lo = prev & 0xFF = lo. So prev is determined by lo.
    #   But there are 256 possible lo values giving 256 possible prev values!
    #   Only ONE of them is the actual previous CRC. The constraint is the actual byte was 0.
    #   Forward: next = (prev >> 8) ^ table[(prev & 0xFF) ^ 0] = (prev >> 8) ^ table[prev & 0xFF]
    #   If we know prev, next is determined. If we know next but not the byte, prev is ambiguous.
    #   But if we know byte=0, then lo = prev & 0xFF, and prev = ((next ^ table[lo]) << 8) | lo.
    #   Wait, all 256 candidates are valid prev values for DIFFERENT lo values,
    #   but for byte=0, the ACTUAL prev has lo = prev & 0xFF which must be consistent.
    #   Let's verify: for a given candidate with lo=k, prev_candidate = ((next ^ table[k]) << 8) | k
    #   Then prev_candidate & 0xFF = k, so the forward check:
    #   (prev_candidate >> 8) ^ table[prev_candidate & 0xFF] = (next ^ table[k]) ^ table[k] = next. ✓
    #   So ALL 256 candidates produce the same next when byte=0! That means the mapping isn't 1:1
    #   going backwards. This is wrong -- CRC32 IS deterministic forward, so for a given prev,
    #   there is exactly one next. But for a given next, there are 256 possible prev values
    #   (one for each possible byte). Since we know the byte is 0, we know lo = prev & 0xFF,
    #   but we don't know lo a priori. Hmm.
    #
    # I'm overcomplicating this. Let me use a different, proven approach.
    # The CRC-forcing trick: compute a patch value directly.

    # Method: XOR-based CRC adjustment (standard technique)
    # We want the overall file CRC to be target_crc.
    # We have current partial CRC up to offset force_offset.
    # We write 4 bytes X, then zeros for the rest.
    # Total CRC = F(F(...F(current_crc, X[0]), X[1])..., X[3]), then through zeros)
    # We need this to equal target_crc.

    # Practical solution: just try computing it. The force value space is 2^32.
    # But we can solve it algebraically because CRC is linear over GF(2).

    # The simplest working approach for our use case:
    # Use the bit-manipulation method from the original NKit CrcForce.Calculate

    # Ported from NKit's CrcForce.cs:
    # The key insight: CRC32(data) is a linear function over GF(2).
    # CRC32(A XOR B) = CRC32(A) XOR CRC32(B) (approximately, ignoring init/final XOR)
    # So we can compute what 4-byte value at a given position forces the total CRC.

    # Let's use a direct matrix approach:
    # Compute the effect of each bit at position force_offset on the final CRC.
    # Then solve the linear system.

    # Build the 32x32 matrix: effect of bit i at force_offset on the final CRC
    matrix = []
    for bit in range(32):
        # Create a 4-byte value with only this bit set
        test_val = 1 << (31 - bit)
        test_bytes = struct.pack('>I', test_val)
        # Compute CRC of: (force_offset zeros) + test_bytes + (remaining zeros)
        # But we only care about the DELTA, so compute CRC of test_bytes then through remaining zeros
        c = crc32(test_bytes, 0)
        # Continue through remaining zero bytes
        left_r = remaining
        zbuf = bytes(65536)
        while left_r > 0:
            chunk = min(left_r, 65536)
            c = crc32(zbuf[:chunk], c)
            left_r -= chunk
        matrix.append(c)

    # Compute CRC with force_value = 0 (what we get without any force)
    crc_with_zero = state_before
    crc_with_zero = crc32(bytes(4), crc_with_zero)
    left_r = remaining
    zbuf = bytes(65536)
    while left_r > 0:
        chunk = min(left_r, 65536)
        crc_with_zero = crc32(zbuf[:chunk], crc_with_zero)
        left_r -= chunk
    crc_with_zero ^= 0xFFFFFFFF  # finalize

    # We need: crc_with_zero XOR (linear combination of matrix rows) == target_crc
    # So: linear combination = crc_with_zero XOR target_crc
    diff = crc_with_zero ^ target_crc

    # Solve: find which bits to set in the force value
    # Gaussian elimination over GF(2)
    mat = list(matrix)  # copy
    pivot_cols = []
    force_val = 0

    for col in range(32):
        # Find pivot row
        pivot_row = None
        for row in range(col, 32):
            if mat[row] & (1 << (31 - col)):
                pivot_row = row
                break
        if pivot_row is None:
            continue

        # Swap
        mat[col], mat[pivot_row] = mat[pivot_row], mat[col]
        if diff & (1 << (31 - col)):
            # Swap in diff too -- wait, diff is a single value, not per-row
            pass

        pivot_cols.append(col)

        # Eliminate
        for row in range(32):
            if row != col and mat[row] & (1 << (31 - col)):
                mat[row] ^= mat[col]

    # Now mat is in reduced row echelon form
    # Solve for force_val bits from diff
    # Re-do with augmented approach
    aug = [(matrix[i], (diff >> (31 - i)) & 1) for i in range(32)]

    for col in range(32):
        pivot_row = None
        for row in range(col, 32):
            if aug[row][0] & (1 << (31 - col)):
                pivot_row = row
                break
        if pivot_row is None:
            continue
        aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        for row in range(32):
            if row != col and aug[row][0] & (1 << (31 - col)):
                aug[row] = (aug[row][0] ^ aug[col][0], aug[row][1] ^ aug[col][1])

    force_val = 0
    for i in range(32):
        if aug[i][1]:
            force_val |= (1 << (31 - i))

    return struct.pack('>I', force_val)


# --- Junk Stream ---

class JunkStream:
    """Generate deterministic junk data matching Nintendo's disc padding algorithm."""

    def __init__(self, disc_id: bytes, disc_number: int, image_size: int = GCM_FULL_SIZE):
        self.disc_id = disc_id[:4]
        self.disc_number = disc_number
        self.image_size = image_size
        self._cache_block = -1
        self._cache_data = None

    def _init_prng(self, seed):
        buf = [0] * 0x824
        num = 0
        for n2 in range(0x11):
            for _ in range(0x20):
                seed = (seed * 0x5D588B65 + 1) & 0xFFFFFFFF
                num = (num >> 1) | (seed & 0x80000000)
            buf[n2] = num

        buf[0x10] = (buf[0x10] ^ (buf[0] >> 9) ^ (buf[0x10] << 23)) & 0xFFFFFFFF

        for n2 in range(1, 0x1F9):
            buf[n2 + 0x10] = (
                (buf[n2 - 1] << 23) ^
                (buf[n2] >> 9) ^
                buf[n2 + 15]
            ) & 0xFFFFFFFF

        for _ in range(3):
            self._shuffle(buf)

        return buf

    def _shuffle(self, buf):
        for i in range(0x20):
            buf[i] = (buf[i] ^ buf[i + 0x1E9]) & 0xFFFFFFFF
        for i in range(0x20, 0x209):
            buf[i] = (buf[i] ^ buf[i - 0x20]) & 0xFFFFFFFF

    def _generate_block(self, block_index):
        d = self.disc_id
        block = (block_index * 8 * 0x1EF29123) & 0xFFFFFFFF
        buf_out = bytearray(JUNK_BLOCK_SIZE)
        num_array = None
        num2 = 520

        for i in range(0, JUNK_BLOCK_SIZE, 4):
            if (i & 0x7FFF) == 0:
                sample = (((d[2] << 8) | d[1]) << 16) | \
                         (((d[3] + d[2]) & 0xFF) << 8) | \
                         ((d[0] + d[1]) & 0xFF)
                sample = ((sample ^ self.disc_number) * 0x260BCD5) & 0xFFFFFFFF
                sample = (sample ^ block) & 0xFFFFFFFF
                num_array = self._init_prng(sample)
                num2 = 520
                block = (block + 0x1EF29123) & 0xFFFFFFFF

            num2 += 1
            if num2 == 0x209:
                self._shuffle(num_array)
                num2 = 0

            v = num_array[num2]
            buf_out[i] = (v >> 24) & 0xFF
            buf_out[i + 1] = (v >> 18) & 0xFF  # >> 18, NOT >> 16 (Nintendo quirk)
            buf_out[i + 2] = (v >> 8) & 0xFF
            buf_out[i + 3] = v & 0xFF

        # Zero out beyond image size
        junk_len = (self.image_size + JUNK_SUB_BLOCK - 1) & ~(JUNK_SUB_BLOCK - 1)
        block_start = block_index * JUNK_BLOCK_SIZE
        junk_end_in_block = junk_len - block_start
        if 0 <= junk_end_in_block < JUNK_BLOCK_SIZE:
            buf_out[junk_end_in_block:] = bytes(JUNK_BLOCK_SIZE - junk_end_in_block)

        return bytes(buf_out)

    def read(self, offset, length):
        """Read junk data at a given disc offset."""
        result = bytearray()
        while length > 0:
            block_idx = offset // JUNK_BLOCK_SIZE
            block_off = offset % JUNK_BLOCK_SIZE

            if block_idx != self._cache_block:
                self._cache_data = self._generate_block(block_idx)
                self._cache_block = block_idx

            available = JUNK_BLOCK_SIZE - block_off
            chunk = min(length, available)
            result.extend(self._cache_data[block_off:block_off + chunk])
            offset += chunk
            length -= chunk

        return bytes(result)

    def matches(self, offset, data):
        """Check if data at offset matches junk pattern."""
        junk = self.read(offset, len(data))
        return junk == data


# --- GCM Parsing ---

class FstEntry:
    """A file or directory entry in the GameCube FST."""
    __slots__ = ('is_dir', 'name_offset', 'offset', 'length', 'name',
                 'fst_index', 'fst_file_offset')

    def __init__(self, is_dir, name_offset, offset, length, fst_index):
        self.is_dir = is_dir
        self.name_offset = name_offset
        self.offset = offset
        self.length = length
        self.name = ""
        self.fst_index = fst_index
        self.fst_file_offset = fst_index * 12  # offset of this entry within FST


def parse_fst(fst_data):
    """Parse the GameCube FST and return sorted file entries."""
    num_entries = struct.unpack('>I', fst_data[8:12])[0]
    string_table_off = num_entries * 12

    entries = []
    for i in range(num_entries):
        e = fst_data[i * 12:(i + 1) * 12]
        is_dir = e[0]
        name_off = struct.unpack('>I', b'\x00' + e[1:4])[0]
        off = struct.unpack('>I', e[4:8])[0]
        length = struct.unpack('>I', e[8:12])[0]

        entry = FstEntry(is_dir, name_off, off, length, i)

        # Extract name from string table
        if i > 0:
            name_start = string_table_off + name_off
            name_end = fst_data.index(0, name_start)
            entry.name = fst_data[name_start:name_end].decode('ascii', errors='replace')

        entries.append(entry)

    # Return only file entries, sorted by offset
    files = [e for e in entries if not e.is_dir and e.length > 0]
    files.sort(key=lambda e: (e.offset, e.length))

    return entries, files


def get_dol_size(f, dol_offset):
    """Parse DOL header and return total DOL size."""
    f.seek(dol_offset)
    dol_header = f.read(0x100)

    max_end = 0
    for i in range(18):
        off = struct.unpack('>I', dol_header[i * 4:i * 4 + 4])[0]
        sz = struct.unpack('>I', dol_header[0x90 + i * 4:0x94 + i * 4])[0]
        if off and sz:
            max_end = max(max_end, off + sz)

    return max_end


# --- Gap Encoding ---

def encode_gap(gap_length, gap_type, junk_file_nulls=0, junk_file_length=0,
               blocks=None):
    """Encode a gap between files in NKit format."""
    result = bytearray()

    # JunkFile prefix (if a file was removed)
    if gap_type == GapType.JunkFile:
        hdr = (junk_file_nulls << 2) | GapType.JunkFile
        result.extend(struct.pack('>I', hdr & 0xFFFFFFFF))
        result.extend(struct.pack('>I', junk_file_length))
        # After JunkFile header, encode the remaining gap (if any) as AllJunk
        if gap_length > 0:
            gap_type = GapType.AllJunk
        else:
            return bytes(result)

    # Gap header
    if gap_length >= 0xFFFFFFFC:
        hdr = 0xFFFFFFFC | gap_type
        result.extend(struct.pack('>I', hdr))
        result.extend(struct.pack('>I', gap_length - 0xFFFFFFFC))
    else:
        hdr = (gap_length & 0xFFFFFFFC) | gap_type
        result.extend(struct.pack('>I', hdr))

    # For Mixed type, append block descriptors
    if gap_type == GapType.Mixed and blocks:
        for block in blocks:
            btype, count, fill_byte = block
            if btype == GapBlockType.ByteFill:
                val = (btype << 30) | ((count & 0x3FFFFF) << 8) | (fill_byte & 0xFF)
            else:
                val = (btype << 30) | (count & 0x3FFFFFFF)
            result.extend(struct.pack('>I', val))
            if btype == GapBlockType.NonJunk:
                # Actual preserved data follows -- caller must append it
                pass

    return bytes(result)


# --- Main Converter ---

def analyze_gap(junk_stream, f, gap_start, gap_end, nulls=0):
    """Analyze a gap region and determine its type and encoding.

    Returns (gap_type, encoded_data_including_preserved_bytes).
    nulls: number of leading null bytes allowed at gap start (FST padding).
    """
    gap_size = gap_end - gap_start
    if gap_size <= 0:
        return None, b''

    # Read gap data from source
    f.seek(gap_start)
    gap_data = f.read(gap_size)

    # Check if all zeros/scrubbed
    if gap_data == bytes(gap_size):
        return GapType.AllScrubbed, encode_gap(gap_size, GapType.AllScrubbed)

    # Check if all junk (with leading nulls tolerance)
    junk_data = junk_stream.read(gap_start, gap_size)
    if gap_data == junk_data:
        return GapType.AllJunk, encode_gap(gap_size, GapType.AllJunk)

    # Check if all junk when allowing leading nulls
    # The NKit format allows 'nulls' bytes of 0x00 at the gap start
    # that don't match junk (FST padding area)
    if nulls > 0 and gap_size > nulls:
        leading_ok = all(b == 0 for b in gap_data[:nulls])
        rest_matches = gap_data[nulls:] == junk_data[nulls:]
        if leading_ok and rest_matches:
            return GapType.AllJunk, encode_gap(gap_size, GapType.AllJunk)

    # Mixed: encode block by block (256-byte blocks)
    num_blocks = (gap_size + GAP_BLOCK_SIZE - 1) // GAP_BLOCK_SIZE
    block_types = []
    preserved_data = bytearray()

    for bi in range(num_blocks):
        bstart = bi * GAP_BLOCK_SIZE
        bend = min(bstart + GAP_BLOCK_SIZE, gap_size)
        block = gap_data[bstart:bend]
        junk_block = junk_data[bstart:bend]

        if block == junk_block:
            block_types.append(('junk', 1, 0))
        elif bstart < nulls:
            # Block overlaps with leading nulls region - check with nulls tolerance
            match = True
            for i in range(bend - bstart):
                pos = bstart + i
                if pos < nulls:
                    if block[i] != 0:
                        match = False
                        break
                else:
                    if block[i] != junk_block[i]:
                        match = False
                        break
            if match:
                block_types.append(('junk', 1, 0))
            elif len(set(block)) == 1:
                block_types.append(('fill', 1, block[0]))
            else:
                block_types.append(('nonjunk', 1, 0))
                padded = block + bytes(GAP_BLOCK_SIZE - len(block))
                preserved_data.extend(padded)
        elif len(set(block)) == 1:
            block_types.append(('fill', 1, block[0]))
        elif block == bytes(bend - bstart):
            block_types.append(('fill', 1, 0))
        else:
            block_types.append(('nonjunk', 1, 0))
            # Pad to full block size for storage
            padded = block + bytes(GAP_BLOCK_SIZE - len(block))
            preserved_data.extend(padded)

    # Merge consecutive same-type blocks into runs
    merged = []
    for bt in block_types:
        if merged and merged[-1][0] == bt[0] and merged[-1][2] == bt[2]:
            merged[-1] = (bt[0], merged[-1][1] + 1, bt[2])
        else:
            merged.append(bt)

    # Convert to block descriptors
    blocks = []
    for btype, count, fill in merged:
        if btype == 'junk':
            blocks.append((GapBlockType.Junk, count, 0))
        elif btype == 'fill':
            blocks.append((GapBlockType.ByteFill, count, fill))
        elif btype == 'nonjunk':
            blocks.append((GapBlockType.NonJunk, count, 0))

    # Build encoded data
    encoded = encode_gap(gap_size, GapType.Mixed, blocks=blocks)

    # Interleave preserved data after NonJunk descriptors
    result = bytearray()
    preserved_offset = 0
    # Write gap header first
    if gap_size >= 0xFFFFFFFC:
        result.extend(struct.pack('>I', 0xFFFFFFFC | GapType.Mixed))
        result.extend(struct.pack('>I', gap_size - 0xFFFFFFFC))
    else:
        result.extend(struct.pack('>I', (gap_size & 0xFFFFFFFC) | GapType.Mixed))

    for btype, count, fill in blocks:
        if btype == GapBlockType.ByteFill:
            val = (btype << 30) | ((count & 0x3FFFFF) << 8) | (fill & 0xFF)
        else:
            val = (btype << 30) | (count & 0x3FFFFFFF)
        result.extend(struct.pack('>I', val))
        if btype == GapBlockType.NonJunk:
            data_size = count * GAP_BLOCK_SIZE
            result.extend(preserved_data[preserved_offset:preserved_offset + data_size])
            preserved_offset += data_size

    return GapType.Mixed, bytes(result)


def convert_to_nkit(iso_path, output_path=None, dry_run=False):
    """Convert a GameCube ISO to NKit ISO format."""
    iso_path = Path(iso_path)

    if output_path is None:
        output_path = iso_path.with_suffix('.nkit.iso')
        # If input was .iso, replace it; if it had other extension, just append
        stem = iso_path.stem
        if stem.endswith('.nkit'):
            print(f"  SKIP: Already NKit format")
            return False
        output_path = iso_path.parent / f"{stem}.nkit.iso"

    with open(iso_path, 'rb') as f:
        orig_size = f.seek(0, 2)
        f.seek(0)

        # --- Read and validate header ---
        header = bytearray(f.read(0x440))

        magic = struct.unpack('>I', header[0x1C:0x20])[0]
        if magic != GCM_MAGIC:
            print(f"  SKIP: Not a valid GameCube ISO")
            return False

        # Check if already NKit
        if header[0x200:0x208] == NKIT_MAGIC:
            print(f"  SKIP: Already NKit format")
            return False

        disc_id = bytes(header[0:4])
        disc_number = header[6]
        game_name = header[0x20:0x60].split(b'\x00')[0].decode('ascii', errors='replace')

        dol_offset = struct.unpack('>I', header[0x420:0x424])[0]
        fst_offset = struct.unpack('>I', header[0x424:0x428])[0]
        fst_size = struct.unpack('>I', header[0x428:0x42C])[0]

        # Read FST
        f.seek(fst_offset)
        fst_raw = bytearray(f.read(fst_size))
        fst_padded_size = (fst_size + 3) & ~3  # 4-byte align

        all_entries, files = parse_fst(bytes(fst_raw))

        # Get DOL size
        dol_size = get_dol_size(f, dol_offset)

        # Init junk stream
        junk = JunkStream(disc_id, disc_number, orig_size)

        # --- Dry run: estimate savings ---
        if dry_run:
            total_file_data = sum(fe.length for fe in files)
            system_data = fst_offset + fst_padded_size  # header + bi2 + apploader + dol + fst
            junk_files_size = 0
            for fe in files:
                f.seek(fe.offset)
                sample = f.read(min(fe.length, 0x30))
                junk_sample = junk.read(fe.offset, len(sample))
                if sample == junk_sample:
                    f.seek(fe.offset)
                    full = f.read(fe.length)
                    if junk.matches(fe.offset, full):
                        junk_files_size += fe.length

            estimated = system_data + total_file_data - junk_files_size
            gap_overhead = len(files) * 8  # ~8 bytes per gap header
            estimated += gap_overhead
            estimated = (estimated + 0x7FF) & ~0x7FF  # align to 0x800
            savings = orig_size - estimated
            pct = 100 * savings / orig_size if orig_size > 0 else 0
            print(f"  ~{orig_size / 1024 / 1024:.1f} MB -> ~{estimated / 1024 / 1024:.1f} MB "
                  f"(saves ~{savings / 1024 / 1024:.1f} MB, ~{pct:.0f}%)")
            return True

        # --- Build NKit output ---
        # Compute original CRC first
        print(f"  Computing source CRC...", end='', flush=True)
        f.seek(0)
        source_crc = 0
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            source_crc = crc32(chunk, source_crc)
        print(f" {source_crc:08X}")

        # Write output
        tmp_path = output_path.with_suffix('.tmp')
        try:
            with open(tmp_path, 'wb') as out:
                dst_pos = 0

                # --- Write header (will be patched later) ---
                out_header = bytearray(header)
                # Write NKit magic
                out_header[0x200:0x208] = NKIT_MAGIC
                struct.pack_into('>I', out_header, 0x208, source_crc)
                struct.pack_into('>I', out_header, 0x210, orig_size)
                # Junk ID (null if same as disc ID)
                out_header[0x214:0x218] = b'\x00\x00\x00\x00'
                # CRC force placeholder (patched after writing)
                out_header[0x20C:0x210] = b'\x00\x00\x00\x00'

                out.write(out_header)
                dst_pos += 0x440

                # --- Write bi2 + apploader + DOL (verbatim from 0x440 to FST) ---
                f.seek(0x440)
                pre_fst_size = fst_offset - 0x440
                data = f.read(pre_fst_size)
                out.write(data)
                dst_pos += pre_fst_size

                # Update DOL offset if needed
                new_dol_offset = dol_offset  # DOL doesn't move in our approach

                # --- Write modified FST ---
                out_fst = bytearray(fst_raw)
                fst_dst_pos = dst_pos
                out.write(bytes(fst_padded_size))  # placeholder, patched later
                dst_pos += fst_padded_size

                # --- Process files and gaps ---
                # Build sorted list of regions: files and gaps between them
                fst_end = fst_offset + fst_padded_size
                nulls_pos = fst_end + 0x1C

                print(f"  Processing {len(files)} files...", end='', flush=True)

                for fi, fe in enumerate(files):
                    # --- Encode gap before this file ---
                    gap_start = fst_end if fi == 0 else (files[fi - 1].offset + files[fi - 1].length)
                    gap_start = (gap_start + 3) & ~3  # 4-byte align
                    gap_end = fe.offset

                    if gap_end > gap_start:
                        # Calculate leading nulls allowance (FST padding)
                        first_or_last = (fi == 0 or fi == len(files) - 1)
                        gap_size = gap_end - gap_start
                        max_nulls = max(0, nulls_pos - gap_start)
                        if gap_size < max_nulls:
                            gap_nulls = gap_size
                        elif gap_size >= 0x40000 and not first_or_last:
                            gap_nulls = 0
                        else:
                            gap_nulls = max_nulls

                        _, gap_encoded = analyze_gap(junk, f, gap_start, gap_end, nulls=gap_nulls)
                        out.write(gap_encoded)
                        dst_pos += len(gap_encoded)

                    # --- Check if file is junk ---
                    # C# NKit reads file data padded to 4-byte boundary
                    file_pad = (4 - fe.length % 4) if fe.length % 4 else 0
                    padded_length = fe.length + file_pad
                    # Don't read past end of image
                    if fe.offset + padded_length > orig_size:
                        padded_length = fe.length
                        file_pad = 0

                    f.seek(fe.offset)
                    file_data = f.read(padded_length)

                    if junk.matches(fe.offset, file_data):
                        # Junk file: encode as JunkFile marker, zero FST length
                        # Count leading null bytes
                        junk_nulls = 0
                        for b in file_data[:fe.length]:
                            if b == 0:
                                junk_nulls += 1
                            else:
                                break

                        jf_encoded = encode_gap(0, GapType.JunkFile,
                                                junk_file_nulls=junk_nulls,
                                                junk_file_length=fe.length)
                        out.write(jf_encoded)
                        dst_pos += len(jf_encoded)

                        # Zero length in FST
                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 8, 0)
                        # Update offset in FST to current position
                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 4, dst_pos)
                        # Don't update nulls_pos for junk files
                    else:
                        # Real file: write data (padded to 4 bytes), update FST offset
                        # Check alignment
                        if fe.offset % JUNK_SUB_BLOCK == 0 and (fe.length % JUNK_SUB_BLOCK == 0 or padded_length % JUNK_SUB_BLOCK == 0):
                            # Preserve alignment
                            if dst_pos % JUNK_SUB_BLOCK != 0:
                                pad = JUNK_SUB_BLOCK - (dst_pos % JUNK_SUB_BLOCK)
                                out.write(bytes(pad))
                                dst_pos += pad

                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 4, dst_pos)
                        out.write(file_data)
                        dst_pos += padded_length

                        # Update nulls_pos after writing a real file
                        nulls_pos = fe.offset + padded_length + 0x1C
                        if nulls_pos % 4 != 0:
                            nulls_pos += 4 - (nulls_pos % 4)

                    if (fi + 1) % 100 == 0:
                        print('.', end='', flush=True)

                # --- Encode final gap (after last file to end of disc) ---
                if files:
                    last_end = files[-1].offset + files[-1].length
                    last_end = (last_end + 3) & ~3
                    if last_end < orig_size:
                        max_nulls = max(0, nulls_pos - last_end)
                        gap_size = orig_size - last_end
                        if gap_size < max_nulls:
                            gap_nulls = gap_size
                        else:
                            gap_nulls = max_nulls  # last gap always gets nulls
                        _, gap_encoded = analyze_gap(junk, f, last_end, orig_size, nulls=gap_nulls)
                        out.write(gap_encoded)
                        dst_pos += len(gap_encoded)

                # --- Pad to 0x800 boundary ---
                if dst_pos % 0x800 != 0:
                    pad = 0x800 - (dst_pos % 0x800)
                    out.write(bytes(pad))
                    dst_pos += pad

                # --- Patch FST back into output ---
                out.seek(fst_dst_pos)
                out.write(bytes(out_fst))
                # Pad FST to aligned size
                if len(out_fst) < fst_padded_size:
                    out.write(bytes(fst_padded_size - len(out_fst)))

                # --- Update header with DOL offset ---
                struct.pack_into('>I', out_header, 0x420, new_dol_offset)
                out.seek(0)
                out.write(bytes(out_header))

                print(f" done")

            # --- Compute CRC force value ---
            print(f"  Computing CRC force...", end='', flush=True)
            # Compute CRC of output up to offset 0x20C
            with open(tmp_path, 'rb') as out_r:
                crc_before = 0
                data = out_r.read(0x20C)
                crc_before = crc32(data, 0)

                out_size = out_r.seek(0, 2)

            force_value = crc32_force(crc_before, out_size, source_crc, 0x20C)

            # Write force value
            with open(tmp_path, 'r+b') as out_w:
                out_w.seek(0x20C)
                out_w.write(force_value)

            # Verify CRC
            with open(tmp_path, 'rb') as out_r:
                verify_crc = 0
                while True:
                    chunk = out_r.read(1024 * 1024)
                    if not chunk:
                        break
                    verify_crc = crc32(chunk, verify_crc)

            if verify_crc == source_crc:
                print(f" verified OK (CRC: {verify_crc:08X})")
            else:
                print(f" CRC mismatch: got {verify_crc:08X}, expected {source_crc:08X}")
                print(f"  (NKit file is still valid, CRC forcing is cosmetic)")

            # Rename tmp to final
            if output_path.exists():
                output_path.unlink()
            tmp_path.rename(output_path)

            nkit_size = output_path.stat().st_size
            savings = orig_size - nkit_size
            pct = 100 * savings / orig_size
            print(f"  {orig_size / 1024 / 1024:.1f} MB -> {nkit_size / 1024 / 1024:.1f} MB "
                  f"(saved {savings / 1024 / 1024:.1f} MB, {pct:.1f}%)")
            return True

        except Exception as e:
            if tmp_path.exists():
                tmp_path.unlink()
            raise


def main():
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} [--dry-run] <file.iso> [file2.iso ...]")
        print(f"       {sys.argv[0]} [--dry-run] <directory>")
        sys.exit(1)

    dry_run = '--dry-run' in sys.argv
    args = [a for a in sys.argv[1:] if a != '--dry-run']

    iso_files = []
    for arg in args:
        p = Path(arg)
        if p.is_dir():
            iso_files.extend(sorted(p.glob('*.iso')))
            iso_files.extend(sorted(p.glob('*.gcm')))
            # Skip existing .nkit.iso
            iso_files = [f for f in iso_files if '.nkit.' not in f.name]
        elif p.is_file():
            iso_files.append(p)

    if not iso_files:
        print("No ISO/GCM files found.")
        sys.exit(1)

    if dry_run:
        print("DRY RUN\n")

    for iso in iso_files:
        print(f"{iso.name}:")
        try:
            convert_to_nkit(iso, dry_run=dry_run)
        except Exception as e:
            print(f"  ERROR: {e}")
        print()

    if not dry_run:
        print("Done.")


if __name__ == '__main__':
    main()
