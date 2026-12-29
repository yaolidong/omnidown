import 'package:material_ui/material_ui.dart';

/// Minimalist Quiet-Luxury palette ("曜石钛黑 & 宣纸暖白" / Obsidian & Alabaster)
class OmniPalette {
  final bool isDark;
  final Color canvas;
  final Color surface;
  final Color inset;
  final Color elevated;
  final Color barGlass;
  final Color hairline;
  final Color hairlineStrong;
  final Color textPrimary;
  final Color textSecondary;
  final Color textMuted;
  final Color ctaBg;
  final Color ctaFg;
  final Color accent;
  final Color accentSoft;
  final Color emerald;
  final Color emeraldSoft;
  final Color danger;
  final Color dangerSoft;

  const OmniPalette._({
    required this.isDark,
    required this.canvas,
    required this.surface,
    required this.inset,
    required this.elevated,
    required this.barGlass,
    required this.hairline,
    required this.hairlineStrong,
    required this.textPrimary,
    required this.textSecondary,
    required this.textMuted,
    required this.ctaBg,
    required this.ctaFg,
    required this.accent,
    required this.accentSoft,
    required this.emerald,
    required this.emeraldSoft,
    required this.danger,
    required this.dangerSoft,
  });

  static const dark = OmniPalette._(
    isDark: true,
    canvas: Color(0xFF0C0D10),
    surface: Color(0xFF14161B),
    inset: Color(0xFF0E1014),
    elevated: Color(0xFF1C1F26),
    barGlass: Color(0xEE111318),
    hairline: Color(0x13FFFFFF),
    hairlineStrong: Color(0x26FFFFFF),
    textPrimary: Color(0xFFF4F5F7),
    textSecondary: Color(0xFF9BA1AE),
    textMuted: Color(0xFF666D7A),
    ctaBg: Color(0xFFF4F5F7),
    ctaFg: Color(0xFF0C0D10),
    accent: Color(0xFFD4A86A),
    accentSoft: Color(0x22D4A86A),
    emerald: Color(0xFF2EB872),
    emeraldSoft: Color(0x222EB872),
    danger: Color(0xFFE05858),
    dangerSoft: Color(0x20E05858),
  );

  static const light = OmniPalette._(
    isDark: false,
    canvas: Color(0xFFF6F6F4),
    surface: Color(0xFFFFFFFF),
    inset: Color(0xFFF0F0ED),
    elevated: Color(0xFFE7E7E2),
    barGlass: Color(0xF2F8F8F6),
    hairline: Color(0x14101216),
    hairlineStrong: Color(0x26101216),
    textPrimary: Color(0xFF131519),
    textSecondary: Color(0xFF5A606D),
    textMuted: Color(0xFF888E9B),
    ctaBg: Color(0xFF14161B),
    ctaFg: Color(0xFFFFFFFF),
    accent: Color(0xFFA67638),
    accentSoft: Color(0x1AA67638),
    emerald: Color(0xFF1E9458),
    emeraldSoft: Color(0x1A1E9458),
    danger: Color(0xFFC93D3D),
    dangerSoft: Color(0x18C93D3D),
  );

  static OmniPalette of(bool isDark) => isDark ? dark : light;

  ThemeData toThemeData() {
    final scheme = ColorScheme(
      brightness: isDark ? Brightness.dark : Brightness.light,
      primary: accent,
      onPrimary: isDark ? const Color(0xFF14100A) : Colors.white,
      secondary: emerald,
      onSecondary: Colors.white,
      error: danger,
      onError: Colors.white,
      surface: surface,
      onSurface: textPrimary,
      outline: textMuted,
      surfaceContainerLowest: inset,
      surfaceContainer: surface,
      surfaceContainerHigh: elevated,
    );

    return ThemeData(
      useMaterial3: true,
      colorScheme: scheme,
      scaffoldBackgroundColor: canvas,
      dividerColor: hairline,
      splashFactory: InkSparkle.splashFactory,
      cardTheme: CardThemeData(
        color: surface,
        elevation: 0,
        margin: EdgeInsets.zero,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(18),
          side: BorderSide(color: hairline),
        ),
      ),
      bottomSheetTheme: BottomSheetThemeData(
        backgroundColor: surface,
        surfaceTintColor: Colors.transparent,
        dragHandleColor: textMuted.withValues(alpha: 0.45),
        shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
        ),
      ),
      snackBarTheme: SnackBarThemeData(
        backgroundColor: isDark ? const Color(0xFF1E2129) : const Color(0xFF181A20),
        contentTextStyle: const TextStyle(
          color: Color(0xFFF4F5F7),
          fontSize: 13,
          fontWeight: FontWeight.w500,
        ),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
        behavior: SnackBarBehavior.floating,
      ),
    );
  }
}

/// Custom vector brand mark matching the new v3.3 Optical Lens + Porcelain Arrow + Champagne Bar icon 1:1.
class OmniBrandMark extends StatelessWidget {
  final double size;
  final bool subtle;

  const OmniBrandMark({
    super.key,
    this.size = 34,
    this.subtle = false,
  });

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      width: size,
      height: size,
      child: CustomPaint(
        painter: _OmniBrandPainter(subtle: subtle),
      ),
    );
  }
}

class _OmniBrandPainter extends CustomPainter {
  final bool subtle;

  const _OmniBrandPainter({required this.subtle});

  @override
  void paint(Canvas canvas, Size size) {
    final w = size.width;
    final h = size.height;
    final rect = Offset.zero & size;
    final rrect = RRect.fromRectAndRadius(rect, Radius.circular(w * 0.245));

    // Machined obsidian tile
    final bgPaint = Paint()
      ..shader = const LinearGradient(
        begin: Alignment.topCenter,
        end: Alignment.bottomCenter,
        colors: [Color(0xFF1D2028), Color(0xFF111318), Color(0xFF0A0B0F)],
      ).createShader(rect);
    canvas.drawRRect(rrect, bgPaint);

    // Specular hairline rim
    final rimPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.0
      ..shader = LinearGradient(
        begin: Alignment.topCenter,
        end: Alignment.bottomCenter,
        colors: [
          Colors.white.withValues(alpha: subtle ? 0.14 : 0.24),
          Colors.white.withValues(alpha: 0.04),
        ],
      ).createShader(rect);
    canvas.drawRRect(rrect.deflate(0.5), rimPaint);

    final center = Offset(w * 0.5, h * 0.5);
    final lensRadius = w * 0.34;

    // Optical Lens Bezel
    final lensRim = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = (w * 0.028).clamp(0.9, 2.0)
      ..color = Colors.white.withValues(alpha: subtle ? 0.12 : 0.18);
    canvas.drawCircle(center, lensRadius, lensRim);

    // Porcelain White Geometric Arrow
    final strokeW = (w * 0.072).clamp(1.8, 5.5);
    final arrowPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeW
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round
      ..color = const Color(0xFFF6F7F9).withValues(alpha: subtle ? 0.72 : 1.0);

    final shaftTop = h * 0.275;
    final tipY = h * 0.545;
    final wingDx = w * 0.118;
    final wingY = h * 0.432;

    final arrowPath = Path()
      ..moveTo(w * 0.5, shaftTop)
      ..lineTo(w * 0.5, tipY - strokeW * 0.05)
      ..moveTo(w * 0.5 - wingDx, wingY)
      ..lineTo(w * 0.5, tipY)
      ..lineTo(w * 0.5 + wingDx, wingY);
    canvas.drawPath(arrowPath, arrowPaint);

    // Floating Champagne-Titanium Capsule Bar
    final barW = w * 0.275;
    final barH = (h * 0.064).clamp(1.8, 5.0);
    final barRect = RRect.fromRectAndRadius(
      Rect.fromCenter(
        center: Offset(w * 0.5, h * 0.678),
        width: barW,
        height: barH,
      ),
      Radius.circular(barH),
    );
    final barPaint = Paint()
      ..shader = LinearGradient(
        colors: [
          const Color(0xFFF5E2C4).withValues(alpha: subtle ? 0.7 : 1.0),
          const Color(0xFFD09E5F).withValues(alpha: subtle ? 0.7 : 1.0),
        ],
      ).createShader(barRect.outerRect);
    canvas.drawRRect(barRect, barPaint);
  }

  @override
  bool shouldRepaint(covariant _OmniBrandPainter oldDelegate) =>
      oldDelegate.subtle != subtle;
}

/// Minimalist Linear/iOS-style capsule segmented selector (no noisy checkmarks).
class OmniSegmentedCapsule<T> extends StatelessWidget {
  final OmniPalette palette;
  final List<(T value, String label)> items;
  final T selected;
  final ValueChanged<T> onChanged;

  const OmniSegmentedCapsule({
    super.key,
    required this.palette,
    required this.items,
    required this.selected,
    required this.onChanged,
  });

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.all(3),
      decoration: BoxDecoration(
        color: palette.inset,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: palette.hairline),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: items.map((entry) {
          final isSel = entry.$1 == selected;
          return GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTap: () => onChanged(entry.$1),
            child: AnimatedContainer(
              duration: const Duration(milliseconds: 160),
              curve: Curves.easeOutCubic,
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
              decoration: BoxDecoration(
                color: isSel ? palette.elevated : Colors.transparent,
                borderRadius: BorderRadius.circular(7),
                border: Border.all(
                  color: isSel ? palette.hairlineStrong : Colors.transparent,
                ),
              ),
              child: Text(
                entry.$2,
                style: TextStyle(
                  fontSize: 12,
                  fontWeight: isSel ? FontWeight.w600 : FontWeight.w500,
                  letterSpacing: -0.1,
                  color: isSel ? palette.textPrimary : palette.textSecondary,
                ),
              ),
            ),
          );
        }).toList(),
      ),
    );
  }
}

/// Sleek single-row toggle pill with indicator dot (replaces bulky Material Switch in dock).
class OmniTogglePill extends StatelessWidget {
  final OmniPalette palette;
  final String label;
  final bool value;
  final ValueChanged<bool> onChanged;

  const OmniTogglePill({
    super.key,
    required this.palette,
    required this.label,
    required this.value,
    required this.onChanged,
  });

  @override
  Widget build(BuildContext context) {
    return Material(
      color: Colors.transparent,
      child: InkWell(
        borderRadius: BorderRadius.circular(9),
        onTap: () => onChanged(!value),
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 160),
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
          decoration: BoxDecoration(
            color: value ? palette.accentSoft : palette.inset,
            borderRadius: BorderRadius.circular(9),
            border: Border.all(
              color: value
                  ? palette.accent.withValues(alpha: 0.42)
                  : palette.hairline,
            ),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              AnimatedContainer(
                duration: const Duration(milliseconds: 160),
                width: 6.5,
                height: 6.5,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: value ? palette.accent : palette.textMuted.withValues(alpha: 0.45),
                ),
              ),
              const SizedBox(width: 6),
              Text(
                label,
                style: TextStyle(
                  fontSize: 12,
                  fontWeight: value ? FontWeight.w600 : FontWeight.w500,
                  letterSpacing: -0.1,
                  color: value ? palette.textPrimary : palette.textSecondary,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// Low-profile helper capsule button for Omnibox & secondary card actions.
class OmniMicroPillButton extends StatelessWidget {
  final OmniPalette palette;
  final IconData? icon;
  final String label;
  final VoidCallback? onTap;
  final bool primary;

  const OmniMicroPillButton({
    super.key,
    required this.palette,
    this.icon,
    required this.label,
    this.onTap,
    this.primary = false,
  });

  @override
  Widget build(BuildContext context) {
    final disabled = onTap == null;
    final bg = primary ? palette.ctaBg : palette.elevated.withValues(alpha: palette.isDark ? 0.72 : 0.75);
    final fg = primary ? palette.ctaFg : palette.textSecondary;

    return Opacity(
      opacity: disabled ? 0.48 : 1.0,
      child: Material(
        color: Colors.transparent,
        child: InkWell(
          borderRadius: BorderRadius.circular(9),
          onTap: onTap,
          child: Container(
            height: 32,
            padding: const EdgeInsets.symmetric(horizontal: 11),
            decoration: BoxDecoration(
              color: bg,
              borderRadius: BorderRadius.circular(9),
              border: primary ? null : Border.all(color: palette.hairline),
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (icon != null) ...[
                  Icon(icon, size: 14.5, color: fg),
                  const SizedBox(width: 5),
                ],
                Text(
                  label,
                  style: TextStyle(
                    fontSize: 12,
                    fontWeight: primary ? FontWeight.w600 : FontWeight.w500,
                    letterSpacing: -0.1,
                    color: primary ? palette.ctaFg : palette.textPrimary.withValues(alpha: 0.88),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Borderless recessed input field for clean Settings & Creator Studio sheets.
class OmniInsetField extends StatelessWidget {
  final OmniPalette palette;
  final TextEditingController controller;
  final String label;
  final String? hint;
  final String? helper;
  final bool obscureText;

  const OmniInsetField({
    super.key,
    required this.palette,
    required this.controller,
    required this.label,
    this.hint,
    this.helper,
    this.obscureText = false,
  });

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          label,
          style: TextStyle(
            fontSize: 12,
            fontWeight: FontWeight.w600,
            color: palette.textSecondary,
            letterSpacing: -0.1,
          ),
        ),
        const SizedBox(height: 5),
        TextField(
          controller: controller,
          obscureText: obscureText,
          style: TextStyle(
            fontSize: 13.5,
            color: palette.textPrimary,
          ),
          decoration: InputDecoration(
            isDense: true,
            hintText: hint,
            hintStyle: TextStyle(fontSize: 12.5, color: palette.textMuted),
            filled: true,
            fillColor: palette.inset,
            contentPadding:
                const EdgeInsets.symmetric(horizontal: 13, vertical: 11),
            enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(11),
              borderSide: BorderSide(color: palette.hairline),
            ),
            focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(11),
              borderSide: BorderSide(color: palette.accent, width: 1.2),
            ),
          ),
        ),
        if (helper != null) ...[
          const SizedBox(height: 4),
          Text(
            helper!,
            style: TextStyle(fontSize: 11, color: palette.textMuted),
          ),
        ],
      ],
    );
  }
}
