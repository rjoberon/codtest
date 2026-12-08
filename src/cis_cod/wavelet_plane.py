from __future__ import annotations

from array import array

from .binary import get_word, read_one_byte
from .arithmetic_decoder import ArithmeticDecoder

MAX_SUBBANDS = 31
ZERO_TREE_NODE = -126


def s16(value: int) -> int:
    """Convert an integer to Java short semantics.

    Java's short is a signed 16-bit integer. The original decoder stores coefficients and
    reconstructed values in short fields and narrows every intermediate calculation to 16
    bits, which matters for the last wavelet reconstruction pass. Without this step, Python
    keeps the wider integer and tiny off-by-one errors accumulate.
    """
    value = int(value)
    value &= 0xFFFF
    return value - 0x10000 if value >= 0x8000 else value


class WaveletPlaneDecoder:
    def __init__(self):
        self.codec = ArithmeticDecoder()
        self.quantizer = array('h', [0]) * MAX_SUBBANDS
        self.min = array('h', [0]) * MAX_SUBBANDS
        self.max = array('h', [0]) * MAX_SUBBANDS
        self.width = 0
        self.height = 0
        self.levels = 5
        self.mean = 128
        self.yiq_p = None
        self.cod_data_offset = 0
        self.zero_levels = 0
        self.sub_samples = 0

    def input_begin_of_block(self, cod_data, level, subband):
        """Read signed 16-bit max, min, and quantizer metadata for one subband.

        Each value occupies one little-endian word in the stream and is stored in
        the corresponding per-level/subband slot. The bounds are used during
        dequantization; the quantizer count also determines the decoded value range.
        """
        metadata_index = 3 * (self.levels - level) + subband
        self.max[metadata_index] = get_word(cod_data, self.cod_data_offset)
        self.cod_data_offset += 2
        self.min[metadata_index] = get_word(cod_data, self.cod_data_offset)
        self.cod_data_offset += 2
        self.quantizer[metadata_index] = get_word(cod_data, self.cod_data_offset)
        self.cod_data_offset += 2

    def input_end_of_block(self, cod_data):
        """The end of blocks is marked by the ASCII sequence 'cod'"""
        if cod_data[self.cod_data_offset:self.cod_data_offset + 3] == b"cod":
            self.cod_data_offset += 3
            return
        if self.cod_data_offset > 0 and cod_data[self.cod_data_offset - 1:self.cod_data_offset + 2] == b"cod":
            self.cod_data_offset += 2
            return
        if self.cod_data_offset > 1 and cod_data[self.cod_data_offset - 2:self.cod_data_offset + 1] == b"cod":
            self.cod_data_offset += 1

    def read_plane_metadata(self, input_stream):
        """Read this plane's zero-level and subsampling metadata."""
        self.zero_levels = read_one_byte(input_stream)
        # This plane's subsampling flag controls its width, height, and coefficient-buffer size.
        self.sub_samples = read_one_byte(input_stream)
        return True

    def init_decompress(self, width, height, wavelet_levels):
        self.levels = wavelet_levels - self.sub_samples
        self.width = width >> self.sub_samples
        self.height = height >> self.sub_samples
        self.size = self.width * self.height
        # Allocate only this plane's subsampled coefficient grid.
        self.yiq_p = array('h', [0]) * self.size
        return self.yiq_p is not None

    def end_decompress(self):
        pass

    def decompress(self, cod_data, cod_data_offset, level):
        self.cod_data_offset = cod_data_offset
        decoded_values = [0] * (self.width * self.height)
        if level == 0:
            self.input_begin_of_block(cod_data, level, 0)
            self.cod_data_offset = self.codec.decode(cod_data, self.cod_data_offset, decoded_values, 2 * self.quantizer[3 * self.levels] + 1)
            self.input_end_of_block(cod_data)
            if not self.data_rearr(decoded_values, level, 0):
                return -1
        elif level < self.levels - self.zero_levels + 1:
            for subband_index in range(3):
                self.input_begin_of_block(cod_data, level, subband_index)
                if level < self.levels - self.zero_levels:
                    self.cod_data_offset = self.codec.decode(cod_data, self.cod_data_offset, decoded_values, 2 * self.quantizer[3 * (self.levels - level) + subband_index] + 2)
                else:
                    self.cod_data_offset = self.codec.decode(cod_data, self.cod_data_offset, decoded_values, 2 * self.quantizer[3 * (self.levels - level) + subband_index] + 1)
                self.input_end_of_block(cod_data)
                if not self.data_rearr(decoded_values, level, subband_index):
                    return -1
        if cod_data is None:
            return -1
        if level < self.levels - self.zero_levels + 1 and not self.wavelet_dequantization(level):
            return -1
        if level > 0 and not self.wavelet_reconstruction(level):
            return -1
        return self.cod_data_offset

    def set_dequantization(self, quantizer_count, level, direction, band_max, band_min):
        """Rescale decoded values in the selected subband to coefficient values.

        Args:
            quantizer_count: Per-subband quantizer value used as the scale divisor.
            level: Wavelet decomposition level that determines the subband dimensions.
            direction: Lowercase subband selector: ``l`` (low), ``h`` (horizontal),
                ``v`` (vertical), or ``d`` (diagonal).
            band_max: Positive coefficient bound recorded for this subband.
            band_min: Negative coefficient bound recorded for this subband.
        """
        if quantizer_count == 0:
            positive_scale = 0.0
            negative_scale = 0.0
        else:
            positive_scale = band_max / quantizer_count
            negative_scale = band_min / -quantizer_count
        subband_width = self.width >> (level + 1)
        subband_height = self.height >> (level + 1)
        # Direction is a lowercase ASCII subband letter.
        if direction == 'l':   # (LL) low-frequency quadrant at the top-left origin
            coefficient_index = 0
        elif direction == 'h': # (HL) horizontal-detail quadrant, shifted right by half the width
            coefficient_index = subband_width
        elif direction == 'v': # (LH) vertical-detail quadrant, shifted down by half the height
            coefficient_index = subband_height * self.width
        elif direction == 'd': # (HH) diagonal-detail quadrant, shifted right and down
            coefficient_index = subband_height * self.width + subband_width
        else: # unknown directions use the origin, the same offset as l
            coefficient_index = 0
        # Scale the selected subband row by row, skipping the rest of each full-width row.
        for _ in range(subband_height):
            for _ in range(subband_width):
                if self.yiq_p[coefficient_index] > 0:
                    self.yiq_p[coefficient_index] = s16(self.yiq_p[coefficient_index] * positive_scale)
                elif self.yiq_p[coefficient_index] < 0:
                    self.yiq_p[coefficient_index] = s16(self.yiq_p[coefficient_index] * negative_scale)
                coefficient_index += 1
            coefficient_index += self.width - subband_width
        return True

    def wavelet_dequantization(self, level):
        subband_level = self.levels - level
        if level == 0:
            self.set_dequantization(self.quantizer[subband_level * 3],     subband_level - 1, 'l', self.max[subband_level * 3],     self.min[subband_level * 3])
        else:
            self.set_dequantization(self.quantizer[subband_level * 3],     subband_level,     'v', self.max[subband_level * 3],     self.min[subband_level * 3])
            self.set_dequantization(self.quantizer[subband_level * 3 + 1], subband_level,     'h', self.max[subband_level * 3 + 1], self.min[subband_level * 3 + 1])
            self.set_dequantization(self.quantizer[subband_level * 3 + 2], subband_level,     'd', self.max[subband_level * 3 + 2], self.min[subband_level * 3 + 2])
        return True

    def data_rearr(self, decoded_values, level, subband_index):
        yiq_p = self.yiq_p
        decoded_value_index = 0
        subband_start_indices = [0, 0, 0]
        subband_row_offsets = [0, 0, 0]
        subband_column_offsets = [0, 0, 0]
        subband_level = self.levels - level
        subband_shift = subband_level if level == 0 else subband_level + 1
        subband_height = self.height >> subband_shift
        subband_width = self.width >> subband_shift
        # Subbands 0, 1, and 2 occupy the lower-left, upper-right, and lower-right quadrants.
        # Row and column offsets also give each subband's flattened start index using self.width.
        subband_start_indices[1] = subband_width
        subband_start_indices[0] = subband_height * self.width
        subband_start_indices[2] = subband_height * self.width + subband_width
        subband_row_offsets[1] = 0
        subband_column_offsets[1] = subband_width
        subband_row_offsets[0] = subband_height
        subband_column_offsets[0] = 0
        subband_row_offsets[2] = subband_height
        subband_column_offsets[2] = subband_width
        # Level 0 is the coarsest low-frequency (LL) band, stored at the buffer origin.
        if level == 0:
            coefficient_index = 0
            for _ in range(subband_height):
                for _ in range(subband_width):
                    yiq_p[coefficient_index] = s16(decoded_values[decoded_value_index])
                    decoded_value_index += 1
                    coefficient_index += 1
                coefficient_index += self.width - subband_width
        else:
            # Higher levels carry detail subbands; skip coefficients already covered by a zero tree.
            # This reserved decoded value signals a new root; it is not the descendant sentinel.
            zero_tree_threshold = self.quantizer[3 * subband_level + subband_index] + 1
            coefficient_index = subband_start_indices[subband_index]
            for subband_row_index in range(subband_height):
                for subband_column_index in range(subband_width):
                    if yiq_p[coefficient_index] == ZERO_TREE_NODE:
                        # A prior root marked this descendant, so it has no separate decoded value.
                        yiq_p[coefficient_index] = 0
                        coefficient_index += 1
                    else:
                        yiq_p[coefficient_index] = s16(decoded_values[decoded_value_index])
                        decoded_value_index += 1
                        if yiq_p[coefficient_index] == zero_tree_threshold:
                            # This value marks a zero-tree root; mark its descendants and clear it.
                            self.set_up_zero_tree(
                                coefficient_row=subband_row_index + subband_row_offsets[subband_index],
                                coefficient_column=subband_column_index + subband_column_offsets[subband_index],
                                start_level=level,
                                zero_tree_marker=ZERO_TREE_NODE,
                                stop_level=self.levels - self.zero_levels,
                            )
                            yiq_p[coefficient_index] = 0
                        coefficient_index += 1
                coefficient_index += self.width - subband_width
        return True

    def set_up_zero_tree(
        self, coefficient_row, coefficient_column, start_level, zero_tree_marker, stop_level
    ):
        """Mark the descendants of a zero-tree coefficient across wavelet levels.

        Args:
            coefficient_row: Root coefficient row in the current level's grid.
            coefficient_column: Root coefficient column in the current level's grid.
            start_level: First level whose descendants are marked, inclusive.
            zero_tree_marker: Sentinel value written to each descendant coefficient.
            stop_level: Exclusive upper bound for the levels to mark.
        """
        block_size = 2
        block_start_index = (coefficient_row * 2) * self.width + (coefficient_column * 2)
        for _ in range(start_level, stop_level):
            row_index = block_start_index
            for _ in range(block_size):
                for _ in range(block_size):
                    self.yiq_p[row_index] = zero_tree_marker
                    row_index += 1
                row_index += self.width - block_size
            block_size *= 2
            block_start_index *= 2

    def wavelet_reconstruction(self, level):
        region_height = self.height >> (self.levels - level)
        region_width = self.width >> (self.levels - level)
        if level <= self.levels - self.zero_levels:
            return self.wavelet_recons_t(self.yiq_p, region_height, region_width, self.width)
        return self.wavelet_recons_t_fast(self.yiq_p, region_height, region_width, self.width)

    def _reconstruct_left_boundary_columns(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        region_mid = region_width // 2
        region_mid_right = region_mid + 1
        workspace_row_index = 0
        even_column_index = 0
        odd_column_index = 1

        for _ in range(region_height):
            left_boundary = workspace[workspace_row_index]
            left_midpoint = workspace[workspace_row_index + region_mid]
            right_midpoint = workspace[workspace_row_index + region_mid_right]
            midpoint_sum = s16(right_midpoint + left_midpoint) >> 1
            midpoint_difference = s16(right_midpoint - left_midpoint) >> 1

            coefficients[odd_column_index] = s16(left_boundary + midpoint_sum)
            coefficients[even_column_index] = s16(
                left_boundary
                + midpoint_difference
                - left_midpoint
                - (left_midpoint << 1)
            )
            even_column_index += row_stride
            odd_column_index += row_stride
            workspace_row_index += region_width

    def _reconstruct_right_boundary_columns(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        right_midpoint = region_width // 2 - 1
        left_of_right_midpoint = right_midpoint - 1
        right_boundary = region_width - 1
        left_of_right_boundary = right_boundary - 1
        workspace_row_index = 0
        even_column_index = region_width - 2
        odd_column_index = even_column_index + 1

        for _ in range(region_height):
            right_midpoint_value = workspace[workspace_row_index + right_midpoint]
            left_of_right_midpoint_value = workspace[
                workspace_row_index + left_of_right_midpoint
            ]
            right_boundary_value = workspace[workspace_row_index + right_boundary]
            left_of_right_boundary_value = workspace[
                workspace_row_index + left_of_right_boundary
            ]

            coefficients[odd_column_index] = s16(
                right_midpoint_value + (s16(right_boundary_value) >> 1)
            )
            midpoint_prediction = s16(
                right_midpoint_value
                + left_of_right_midpoint_value
                - right_boundary_value
            )
            coefficients[even_column_index] = s16(
                (((midpoint_prediction << 1) + left_of_right_boundary_value) >> 2)
                - right_boundary_value
            )
            even_column_index += row_stride
            odd_column_index += row_stride
            workspace_row_index += region_width

    def _reconstruct_interior_columns(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        interior_column_stop = region_width // 2 - 1
        workspace_row_index = 0
        even_column_index = 2
        odd_column_index = even_column_index + 1

        for _ in range(region_height):
            left_workspace_index = workspace_row_index + 1
            right_midpoint_index = workspace_row_index + region_width // 2 + 2
            left_midpoint_index = right_midpoint_index - 1
            previous_odd_value = coefficients[even_column_index - 1]

            for _ in range(1, interior_column_stop):
                midpoint_average = s16(
                    workspace[right_midpoint_index]
                    + workspace[left_midpoint_index]
                ) >> 1
                odd_value = s16(midpoint_average + workspace[left_workspace_index])
                coefficients[odd_column_index] = odd_value
                coefficients[even_column_index] = s16(
                    (s16(previous_odd_value + odd_value) >> 1)
                    - (workspace[left_midpoint_index] << 1)
                )
                left_workspace_index += 1
                right_midpoint_index += 1
                left_midpoint_index += 1
                even_column_index += 2
                odd_column_index += 2
                previous_odd_value = odd_value

            workspace_row_index += region_width
            even_column_index += row_stride - 2 * interior_column_stop + 2
            odd_column_index = even_column_index + 1

    def _reconstruct_top_workspace_rows(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        workspace_upper_row_index = 0
        workspace_lower_row_index = region_width
        top_coefficient_index = 0
        middle_low_coefficient_index = (region_height // 2 + 1) * row_stride
        middle_coefficient_index = middle_low_coefficient_index - row_stride

        for _ in range(region_width):
            middle_coefficient = coefficients[middle_coefficient_index]
            top_row_base = (
                (coefficients[top_coefficient_index] << 1)
                + coefficients[middle_low_coefficient_index]
            )
            workspace[workspace_lower_row_index] = s16((top_row_base + middle_coefficient) >> 2)
            workspace[workspace_upper_row_index] = s16((top_row_base - (middle_coefficient * 7)) >> 2)

            top_coefficient_index += 1
            middle_low_coefficient_index += 1
            middle_coefficient_index += 1
            workspace_upper_row_index += 1
            workspace_lower_row_index += 1

    def _reconstruct_bottom_workspace_rows(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        workspace_upper_row_index = (region_height - 2) * region_width
        workspace_lower_row_index = workspace_upper_row_index + region_width
        lower_middle_coefficient_index = (
            region_height // 2 - 1
        ) * row_stride
        upper_middle_coefficient_index = lower_middle_coefficient_index - row_stride
        bottom_coefficient_index = (region_height - 1) * row_stride
        above_bottom_coefficient_index = bottom_coefficient_index - row_stride

        for _ in range(region_width):
            bottom_coefficient = coefficients[bottom_coefficient_index]
            workspace[workspace_lower_row_index] = s16(
                (
                    (coefficients[lower_middle_coefficient_index] << 1)
                    + bottom_coefficient
                )
                >> 2
            )
            workspace[workspace_upper_row_index] = s16(
                (
                    s16(
                        coefficients[lower_middle_coefficient_index]
                        + coefficients[upper_middle_coefficient_index]
                    )
                    >> 2
                )
                + (
                    s16(
                        (bottom_coefficient << 1)
                        + coefficients[above_bottom_coefficient_index]
                    )
                    >> 3
                )
                - bottom_coefficient
            )

            lower_middle_coefficient_index += 1
            upper_middle_coefficient_index += 1
            bottom_coefficient_index += 1
            above_bottom_coefficient_index += 1
            workspace_upper_row_index += 1
            workspace_lower_row_index += 1

    def _reconstruct_interior_workspace_rows(
        self, coefficients, workspace, region_height, region_width, row_stride
    ):
        interior_row_stop = region_height // 2 - 1
        workspace_lower_row_index = region_width * 3
        workspace_upper_row_index = region_width * 2
        upper_coefficient_row_index = row_stride
        lower_middle_coefficient_row_index = (
            2 + region_height // 2
        ) * row_stride
        upper_middle_coefficient_row_index = (
            lower_middle_coefficient_row_index - row_stride
        )

        for _ in range(1, interior_row_stop):
            for _ in range(region_width):
                interpolated_value = s16(
                    (
                        s16(coefficients[upper_coefficient_row_index] << 1)
                        + s16(
                            coefficients[lower_middle_coefficient_row_index]
                            + coefficients[upper_middle_coefficient_row_index]
                        )
                    )
                    >> 2
                )
                workspace[workspace_lower_row_index] = interpolated_value
                workspace[workspace_upper_row_index] = s16(
                    (
                        s16(
                            workspace[workspace_upper_row_index - region_width]
                            + interpolated_value
                        )
                        >> 1
                    )
                    - coefficients[upper_middle_coefficient_row_index]
                )

                upper_coefficient_row_index += 1
                lower_middle_coefficient_row_index += 1
                upper_middle_coefficient_row_index += 1
                workspace_lower_row_index += 1
                workspace_upper_row_index += 1

            upper_coefficient_row_index += row_stride - region_width
            lower_middle_coefficient_row_index += row_stride - region_width
            upper_middle_coefficient_row_index = (
                lower_middle_coefficient_row_index - row_stride
            )
            workspace_lower_row_index += region_width
            workspace_upper_row_index += region_width

    def wavelet_recons_t(self, coefficients, region_height, region_width, row_stride):
        workspace = array('h', [0]) * (region_height * region_width)
        self._reconstruct_top_workspace_rows(
            coefficients, workspace, region_height, region_width, row_stride
        )
        self._reconstruct_bottom_workspace_rows(
            coefficients, workspace, region_height, region_width, row_stride
        )
        self._reconstruct_interior_workspace_rows(
            coefficients, workspace, region_height, region_width, row_stride
        )
        self._reconstruct_left_boundary_columns(
            coefficients, workspace, region_height, region_width, row_stride
        )
        self._reconstruct_right_boundary_columns(
            coefficients, workspace, region_height, region_width, row_stride
        )
        self._reconstruct_interior_columns(
            coefficients, workspace, region_height, region_width, row_stride
        )
        return True

    def wavelet_recons_t_fast(self, coefficients, region_height, region_width, row_stride):
        workspace = array('h', [0]) * (region_height * region_width)
        n4 = region_height // 2 - 1
        n5 = region_width * 2
        n6 = n5 + region_width
        n7 = row_stride
        n8 = 0
        for n9 in range(1, n4):
            for n10 in range(region_width):
                workspace[n6] = s16(coefficients[n7] >> 1)
                workspace[n5] = s16((coefficients[n7] + coefficients[n8]) >> 2)
                n7 += 1
                n8 += 1
                n5 += 1
                n6 += 1
            n7 += row_stride - region_width
            n8 = n7 - row_stride
            n5 += region_width
            n6 = n5 + region_width
        n11 = 0
        n12 = region_width
        n13 = 0
        for n14 in range(region_width):
            value = s16(coefficients[n13] >> 1)
            workspace[n12] = value
            workspace[n11] = value
            n13 += 1
            n11 += 1
            n12 += 1
        n15 = (region_height - 2) * region_width
        n16 = n15 + region_width
        n17 = (region_height // 2 - 1) * row_stride
        n18 = n17 - row_stride
        for n19 in range(region_width):
            workspace[n16] = s16(coefficients[n18] >> 1)
            workspace[n15] = s16((coefficients[n17] + coefficients[n18]) >> 2)
            n17 += 1
            n18 += 1
            n15 += 1
            n16 += 1
        n20 = region_width // 2 - 1
        n21 = 0
        n22 = 2
        n23 = n22 + 1
        for n24 in range(region_height):
            n25 = 1
            n26 = 0
            for n27 in range(1, n20):
                coefficients[n23] = s16(workspace[n21 + n25])
                coefficients[n22] = s16((workspace[n21 + n25] + workspace[n21 + n26]) >> 1)
                n25 += 1
                n26 += 1
                n22 += 2
                n23 += 2
            n21 += region_width
            n22 += row_stride - 2 * n20 + 2
            n23 = n22 + 1
        n28 = 0
        n29 = 0
        n30 = 0
        n31 = 1
        for n32 in range(region_height):
            value = s16(workspace[n29 + n28])
            coefficients[n31] = value
            coefficients[n30] = value
            n30 += row_stride
            n31 += row_stride
            n29 += region_width
        n33 = region_width // 2 - 1
        n34 = n33 - 1
        n35 = 0
        n36 = region_width - 2
        n37 = n36 + 1
        for n38 in range(region_height):
            coefficients[n37] = s16(workspace[n35 + n33])
            coefficients[n36] = s16((workspace[n35 + n33] + workspace[n35 + n34]) >> 1)
            n36 += row_stride
            n37 += row_stride
            n35 += region_width
        return True
