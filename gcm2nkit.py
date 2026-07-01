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
    python3 gcm2nkit.py --dry-run game.iso          # Show savings without converting
"""

import struct
import sys
import os
import io
from pathlib import Path
from zlib import crc32 as _crc32


# --- Constants ---

GCM_MAGIC = 0xC2339F3D
GCM_FULL_SIZE = 0x57058000  # 1,459,978,240 bytes (standard GC disc)
JUNK_BLOCK_SIZE = 0x40000   # 256 KB - junk generation block
JUNK_SUB_BLOCK = 0x8000     # 32 KB - PRNG reseed interval
GAP_BLOCK_SIZE = 0x100      # 256 bytes - gap encoding granularity
NKIT_MAGIC = b"NKIT v01"
CRC32_POLY = 0xEDB88320


class GapType:
    """NKit gap classification types (stored in low 2 bits of gap header)."""
    AllJunk = 0       # Entire gap matches disc junk pattern
    AllScrubbed = 1   # Entire gap is zeroed
    Mixed = 2         # Block-by-block encoding with descriptors
    JunkFile = 3      # FST file whose content is entirely junk


class GapBlockType:
    """Block descriptor types within a Mixed gap (stored in high 2 bits)."""
    Junk = 0       # Block matches junk pattern
    NonJunk = 1    # Block preserved verbatim
    ByteFill = 2   # Block filled with a single byte value
    Repeat = 3     # Reserved


# --- CRC32 ---

def crc32(data, value=0):
    """CRC32 with unsigned 32-bit result."""
    return _crc32(data, value) & 0xFFFFFFFF


def _crc32_zero_pad(crc, length):
    """Advance CRC state through `length` zero bytes."""
    buf = bytes(65536)
    while length > 0:
        chunk = min(length, 65536)
        crc = crc32(buf[:chunk], crc)
        length -= chunk
    return crc


def crc32_force(current_crc, total_size, target_crc, force_offset):
    """Compute 4 bytes at force_offset that make the file CRC equal target_crc.

    Uses GF(2) linearity of CRC32: build a 32x32 bit-effect matrix for the
    force position, then solve via Gaussian elimination.

    Args:
        current_crc: CRC32 of file bytes [0, force_offset) (finalized).
        total_size:  Total file size in bytes.
        target_crc:  Desired CRC32 of the complete file.
        force_offset: Byte offset where the 4-byte force value is placed.

    Returns:
        4 bytes (big-endian) to write at force_offset.
    """
    remaining = total_size - force_offset - 4
    state_before = current_crc ^ 0xFFFFFFFF  # un-finalize

    # Build 32x32 matrix: column i = final CRC effect of setting bit i
    # in the 4-byte force value (all other bytes zero)
    matrix = []
    for bit in range(32):
        test_bytes = struct.pack('>I', 1 << (31 - bit))
        c = _crc32_zero_pad(crc32(test_bytes, 0), remaining)
        matrix.append(c)

    # CRC with force_value=0 (baseline)
    crc_with_zero = _crc32_zero_pad(crc32(bytes(4), state_before), remaining)
    crc_with_zero ^= 0xFFFFFFFF  # finalize

    # Target difference vector
    diff = crc_with_zero ^ target_crc

    # Gaussian elimination over GF(2) with augmented bit
    aug = [(matrix[i], (diff >> (31 - i)) & 1) for i in range(32)]
    for col in range(32):
        mask = 1 << (31 - col)
        pivot = next((r for r in range(col, 32) if aug[r][0] & mask), None)
        if pivot is None:
            continue
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for row in range(32):
            if row != col and aug[row][0] & mask:
                aug[row] = (aug[row][0] ^ aug[col][0], aug[row][1] ^ aug[col][1])

    force_val = 0
    for i in range(32):
        if aug[i][1]:
            force_val |= 1 << (31 - i)

    return struct.pack('>I', force_val)


# --- Junk Stream ---

class JunkStream:
    """Generate deterministic junk data matching Nintendo's disc padding.

    GameCube discs fill unused space with a deterministic PRNG pattern seeded
    from the disc ID. The PRNG reseeds every 32 KB sub-block.
    """

    def __init__(self, disc_id, disc_number, image_size=GCM_FULL_SIZE):
        self.disc_id = disc_id[:4]
        self.disc_number = disc_number
        self.image_size = image_size
        self._cache_block = -1
        self._cache_data = None

    def _init_prng(self, seed):
        """Initialize PRNG state array from seed."""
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
        """Advance PRNG state by one shuffle cycle."""
        for i in range(0x20):
            buf[i] = (buf[i] ^ buf[i + 0x1E9]) & 0xFFFFFFFF
        for i in range(0x20, 0x209):
            buf[i] = (buf[i] ^ buf[i - 0x20]) & 0xFFFFFFFF

    def _generate_block(self, block_index):
        """Generate one 256 KB junk block."""
        d = self.disc_id
        block = (block_index * 8 * 0x1EF29123) & 0xFFFFFFFF
        buf_out = bytearray(JUNK_BLOCK_SIZE)
        num_array = None
        num2 = 520

        for i in range(0, JUNK_BLOCK_SIZE, 4):
            # Reseed PRNG at each 32 KB sub-block boundary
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
            buf_out[i + 1] = (v >> 18) & 0xFF  # >>18 not >>16 (Nintendo quirk)
            buf_out[i + 2] = (v >> 8) & 0xFF
            buf_out[i + 3] = v & 0xFF

        # Zero out beyond image boundary (aligned to sub-block)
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
        """Check if data at offset matches the expected junk pattern."""
        return self.read(offset, len(data)) == data


# --- GCM Disc Parsing ---

class FstEntry:
    """A file entry in the GameCube FST (File System Table)."""
    __slots__ = ('is_dir', 'name_offset', 'offset', 'length', 'name',
                 'fst_index', 'fst_file_offset')

    def __init__(self, is_dir, name_offset, offset, length, fst_index):
        self.is_dir = is_dir
        self.name_offset = name_offset
        self.offset = offset
        self.length = length
        self.name = ""
        self.fst_index = fst_index
        self.fst_file_offset = fst_index * 12


def parse_fst(fst_data):
    """Parse the FST and return (all_entries, sorted_file_entries)."""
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
        if i > 0:
            name_start = string_table_off + name_off
            name_end = fst_data.index(0, name_start)
            entry.name = fst_data[name_start:name_end].decode('ascii', errors='replace')
        entries.append(entry)

    files = [e for e in entries if not e.is_dir and e.length > 0]
    files.sort(key=lambda e: (e.offset, e.length))
    return entries, files


def get_dol_size(f, dol_offset):
    """Parse DOL header to compute total DOL size (18 sections)."""
    f.seek(dol_offset)
    dol_header = f.read(0x100)

    max_end = 0
    for i in range(18):
        off = struct.unpack('>I', dol_header[i * 4:i * 4 + 4])[0]
        sz = struct.unpack('>I', dol_header[0x90 + i * 4:0x94 + i * 4])[0]
        if off and sz:
            max_end = max(max_end, off + sz)
    return max_end


# --- NKit Gap Encoding ---

def encode_gap(gap_length, gap_type, junk_file_nulls=0, junk_file_length=0,
               blocks=None):
    """Encode a gap header. Returns the encoded bytes (without preserved data)."""
    result = bytearray()

    if gap_type == GapType.JunkFile:
        hdr = (junk_file_nulls << 2) | GapType.JunkFile
        result.extend(struct.pack('>I', hdr & 0xFFFFFFFF))
        result.extend(struct.pack('>I', junk_file_length))
        if gap_length > 0:
            gap_type = GapType.AllJunk
        else:
            return bytes(result)

    if gap_length >= 0xFFFFFFFC:
        result.extend(struct.pack('>I', 0xFFFFFFFC | gap_type))
        result.extend(struct.pack('>I', gap_length - 0xFFFFFFFC))
    else:
        result.extend(struct.pack('>I', (gap_length & 0xFFFFFFFC) | gap_type))

    if gap_type == GapType.Mixed and blocks:
        for btype, count, fill_byte in blocks:
            if btype == GapBlockType.ByteFill:
                val = (btype << 30) | ((count & 0x3FFFFF) << 8) | (fill_byte & 0xFF)
            else:
                val = (btype << 30) | (count & 0x3FFFFFFF)
            result.extend(struct.pack('>I', val))

    return bytes(result)


def analyze_gap(junk_stream, f, gap_start, gap_end, nulls=0):
    """Analyze a gap region and return (gap_type, encoded_bytes).

    The `nulls` parameter specifies how many leading bytes at the gap start
    are allowed to be zero without matching junk (FST padding tolerance).
    The NKit decoder regenerates these as zeros followed by junk data.
    """
    gap_size = gap_end - gap_start
    if gap_size <= 0:
        return None, b''

    f.seek(gap_start)
    gap_data = f.read(gap_size)

    # All zeros → scrubbed
    if gap_data == bytes(gap_size):
        return GapType.AllScrubbed, encode_gap(gap_size, GapType.AllScrubbed)

    # Exact junk match
    junk_data = junk_stream.read(gap_start, gap_size)
    if gap_data == junk_data:
        return GapType.AllJunk, encode_gap(gap_size, GapType.AllJunk)

    # Junk match with leading nulls tolerance
    if nulls > 0 and gap_size > nulls:
        if all(b == 0 for b in gap_data[:nulls]) and gap_data[nulls:] == junk_data[nulls:]:
            return GapType.AllJunk, encode_gap(gap_size, GapType.AllJunk)

    # Mixed: classify each 256-byte block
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
            # Block overlaps leading nulls region — compare with tolerance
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
                preserved_data.extend(block + bytes(GAP_BLOCK_SIZE - len(block)))
        elif len(set(block)) == 1:
            block_types.append(('fill', 1, block[0]))
        elif block == bytes(bend - bstart):
            block_types.append(('fill', 1, 0))
        else:
            block_types.append(('nonjunk', 1, 0))
            preserved_data.extend(block + bytes(GAP_BLOCK_SIZE - len(block)))

    # Merge consecutive runs of the same type
    merged = []
    for bt in block_types:
        if merged and merged[-1][0] == bt[0] and merged[-1][2] == bt[2]:
            merged[-1] = (bt[0], merged[-1][1] + 1, bt[2])
        else:
            merged.append(bt)

    # Convert to NKit block descriptors
    blocks = []
    for btype, count, fill in merged:
        if btype == 'junk':
            blocks.append((GapBlockType.Junk, count, 0))
        elif btype == 'fill':
            blocks.append((GapBlockType.ByteFill, count, fill))
        elif btype == 'nonjunk':
            blocks.append((GapBlockType.NonJunk, count, 0))

    # Build final encoded output with interleaved preserved data
    result = bytearray()
    if gap_size >= 0xFFFFFFFC:
        result.extend(struct.pack('>I', 0xFFFFFFFC | GapType.Mixed))
        result.extend(struct.pack('>I', gap_size - 0xFFFFFFFC))
    else:
        result.extend(struct.pack('>I', (gap_size & 0xFFFFFFFC) | GapType.Mixed))

    preserved_offset = 0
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


# --- NKit Converter ---

def convert_to_nkit(iso_path, output_path=None, dry_run=False):
    """Convert a GameCube ISO to NKit ISO format."""
    iso_path = Path(iso_path)

    if output_path is None:
        stem = iso_path.stem
        if stem.endswith('.nkit'):
            print(f"  SKIP: Already NKit format")
            return False
        output_path = iso_path.parent / f"{stem}.nkit.iso"

    with open(iso_path, 'rb') as f:
        orig_size = f.seek(0, 2)
        f.seek(0)

        # --- Validate disc header ---
        header = bytearray(f.read(0x440))

        if struct.unpack('>I', header[0x1C:0x20])[0] != GCM_MAGIC:
            print(f"  SKIP: Not a valid GameCube ISO")
            return False
        if header[0x200:0x208] == NKIT_MAGIC:
            print(f"  SKIP: Already NKit format")
            return False

        disc_id = bytes(header[0:4])
        disc_number = header[6]
        dol_offset = struct.unpack('>I', header[0x420:0x424])[0]
        fst_offset = struct.unpack('>I', header[0x424:0x428])[0]
        fst_size = struct.unpack('>I', header[0x428:0x42C])[0]

        # Read and parse FST
        f.seek(fst_offset)
        fst_raw = bytearray(f.read(fst_size))
        fst_padded_size = (fst_size + 3) & ~3
        all_entries, files = parse_fst(bytes(fst_raw))

        dol_size = get_dol_size(f, dol_offset)
        junk = JunkStream(disc_id, disc_number, orig_size)

        # --- Dry run: estimate savings ---
        if dry_run:
            total_file_data = sum(fe.length for fe in files)
            system_data = fst_offset + fst_padded_size
            junk_files_size = 0
            for fe in files:
                f.seek(fe.offset)
                sample = f.read(min(fe.length, 0x30))
                if junk.read(fe.offset, len(sample)) == sample:
                    f.seek(fe.offset)
                    if junk.matches(fe.offset, f.read(fe.length)):
                        junk_files_size += fe.length

            estimated = system_data + total_file_data - junk_files_size
            estimated += len(files) * 8
            estimated = (estimated + 0x7FF) & ~0x7FF
            savings = orig_size - estimated
            pct = 100 * savings / orig_size if orig_size > 0 else 0
            print(f"  ~{orig_size / 1024 / 1024:.1f} MB -> ~{estimated / 1024 / 1024:.1f} MB "
                  f"(saves ~{savings / 1024 / 1024:.1f} MB, ~{pct:.0f}%)")
            return True

        # --- Compute source CRC ---
        print(f"  Computing source CRC...", end='', flush=True)
        f.seek(0)
        source_crc = 0
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            source_crc = crc32(chunk, source_crc)
        print(f" {source_crc:08X}")

        # --- Build NKit output ---
        tmp_path = output_path.with_suffix('.tmp')
        try:
            with open(tmp_path, 'wb') as out:
                dst_pos = 0

                # Write NKit header (patched at end with CRC force value)
                out_header = bytearray(header)
                out_header[0x200:0x208] = NKIT_MAGIC
                struct.pack_into('>I', out_header, 0x208, source_crc)
                struct.pack_into('>I', out_header, 0x210, orig_size)
                out_header[0x214:0x218] = b'\x00\x00\x00\x00'
                out_header[0x20C:0x210] = b'\x00\x00\x00\x00'
                out.write(out_header)
                dst_pos += 0x440

                # Write bi2 + apploader + DOL verbatim
                f.seek(0x440)
                pre_fst_data = f.read(fst_offset - 0x440)
                out.write(pre_fst_data)
                dst_pos += len(pre_fst_data)

                new_dol_offset = dol_offset

                # Write FST placeholder (patched after file processing)
                out_fst = bytearray(fst_raw)
                fst_dst_pos = dst_pos
                out.write(bytes(fst_padded_size))
                dst_pos += fst_padded_size

                # --- Process files and gaps ---
                fst_end = fst_offset + fst_padded_size
                # nulls_pos tracks FST padding tolerance: 0x1C bytes after each
                # file/FST boundary are allowed to be zeros in gap analysis
                nulls_pos = fst_end + 0x1C

                print(f"  Processing {len(files)} files...", end='', flush=True)

                for fi, fe in enumerate(files):
                    # Encode gap before this file
                    prev_end = fst_end if fi == 0 else files[fi - 1].offset + files[fi - 1].length
                    gap_start = (prev_end + 3) & ~3
                    gap_end = fe.offset

                    if gap_end > gap_start:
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

                    # Read file data padded to 4-byte boundary (matches C# NKit behavior)
                    file_pad = (4 - fe.length % 4) if fe.length % 4 else 0
                    padded_length = fe.length + file_pad
                    if fe.offset + padded_length > orig_size:
                        padded_length = fe.length
                        file_pad = 0

                    f.seek(fe.offset)
                    file_data = f.read(padded_length)

                    if junk.matches(fe.offset, file_data):
                        # Junk file: replace with compact marker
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

                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 8, 0)
                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 4, dst_pos)
                    else:
                        # Real file: preserve 32 KB alignment for aligned files
                        if fe.offset % JUNK_SUB_BLOCK == 0 and \
                                (fe.length % JUNK_SUB_BLOCK == 0 or padded_length % JUNK_SUB_BLOCK == 0):
                            if dst_pos % JUNK_SUB_BLOCK != 0:
                                pad = JUNK_SUB_BLOCK - (dst_pos % JUNK_SUB_BLOCK)
                                out.write(bytes(pad))
                                dst_pos += pad

                        struct.pack_into('>I', out_fst, fe.fst_file_offset + 4, dst_pos)
                        out.write(file_data)
                        dst_pos += padded_length

                        nulls_pos = fe.offset + padded_length + 0x1C
                        if nulls_pos % 4 != 0:
                            nulls_pos += 4 - (nulls_pos % 4)

                    if (fi + 1) % 100 == 0:
                        print('.', end='', flush=True)

                # Final gap (after last file to end of disc)
                if files:
                    last_end = (files[-1].offset + files[-1].length + 3) & ~3
                    if last_end < orig_size:
                        max_nulls = max(0, nulls_pos - last_end)
                        gap_size = orig_size - last_end
                        gap_nulls = gap_size if gap_size < max_nulls else max_nulls
                        _, gap_encoded = analyze_gap(junk, f, last_end, orig_size, nulls=gap_nulls)
                        out.write(gap_encoded)
                        dst_pos += len(gap_encoded)

                # Pad output to 0x800 boundary
                if dst_pos % 0x800 != 0:
                    pad = 0x800 - (dst_pos % 0x800)
                    out.write(bytes(pad))
                    dst_pos += pad

                # Patch FST with updated file offsets
                out.seek(fst_dst_pos)
                out.write(bytes(out_fst))
                if len(out_fst) < fst_padded_size:
                    out.write(bytes(fst_padded_size - len(out_fst)))

                # Patch header with DOL offset
                struct.pack_into('>I', out_header, 0x420, new_dol_offset)
                out.seek(0)
                out.write(bytes(out_header))

                print(f" done")

            # --- CRC forcing ---
            print(f"  Computing CRC force...", end='', flush=True)
            with open(tmp_path, 'rb') as out_r:
                crc_before = crc32(out_r.read(0x20C))
                out_size = out_r.seek(0, 2)

            force_value = crc32_force(crc_before, out_size, source_crc, 0x20C)

            with open(tmp_path, 'r+b') as out_w:
                out_w.seek(0x20C)
                out_w.write(force_value)

            # Verify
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
