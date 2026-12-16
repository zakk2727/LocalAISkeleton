using UnityEngine;

namespace ARIA.HUD
{
    /// <summary>
    /// Centralized amber-gold holographic palette and rich-text hex tokens for ARIA HUD.
    /// </summary>
    public static class AriaHudTheme
    {
        // --- Core Surfaces & Containers ---
        public static readonly Color32 ModalBackdrop = new Color32(5, 3, 2, 190);
        public static readonly Color32 SliderTrackBg = new Color32(10, 7, 4, 255);
        public static readonly Color32 SlotCardBg = new Color32(12, 8, 4, 235);
        public static readonly Color32 PanelBg = new Color32(13, 9, 5, 220);
        public static readonly Color32 PanelBgSolid = new Color32(13, 9, 5, 245);
        public static readonly Color32 SessionRowBg = new Color32(18, 12, 6, 180);
        public static readonly Color32 CardBg = new Color32(18, 12, 6, 225);
        public static readonly Color32 RowBg = new Color32(20, 13, 6, 220);
        public static readonly Color32 AccordionBg = new Color32(24, 16, 8, 200);
        public static readonly Color32 HeaderBg = new Color32(26, 17, 8, 240);
        public static readonly Color32 HeaderBgSolid = new Color32(26, 17, 8, 250);
        public static readonly Color32 ButtonBg = new Color32(28, 18, 9, 235);
        public static readonly Color32 SubHeaderBg = new Color32(30, 20, 10, 240);
        public static readonly Color32 SessionActiveBg = new Color32(75, 44, 14, 210);
        public static readonly Color32 DangerBg = new Color32(90, 24, 12, 235);

        // --- Gold & Amber Accents / Borders ---
        public static readonly Color32 GoldPrimary = new Color32(232, 155, 60, 255);
        public static readonly Color32 GoldSecondary = new Color32(217, 138, 60, 255);
        public static readonly Color32 GoldSegment = new Color32(217, 138, 60, 230);
        public static readonly Color32 GoldMuted = new Color32(158, 123, 79, 255);
        public static readonly Color32 GoldIdle = new Color32(168, 130, 82, 255);
        public static readonly Color32 GoldBorder = new Color32(168, 100, 32, 190);
        public static readonly Color32 GoldBorderBright = new Color32(168, 100, 32, 210);
        public static readonly Color32 GoldBorderSubtle = new Color32(168, 100, 32, 170);
        public static readonly Color32 GoldBorderDim = new Color32(120, 72, 24, 150);

        // --- Typography ---
        public static readonly Color32 TextWarm = new Color32(245, 214, 168, 255);
        public static readonly Color32 TextWarmMuted = new Color32(195, 165, 120, 255);
        public static readonly Color32 DirTint = new Color32(140, 210, 255, 255);

        // --- Status & Telemetry Colors ---
        public static readonly Color32 StatusQueued = new Color32(168, 162, 158, 255);
        public static readonly Color32 StatusRunning = GoldPrimary;
        public static readonly Color32 StatusCompleted = new Color32(52, 211, 153, 255);
        public static readonly Color32 StatusFailed = new Color32(239, 68, 68, 255);
        public static readonly Color32 StatusCancelled = new Color32(251, 146, 60, 255);
        public static readonly Color32 StatusErrorSoft = new Color32(255, 107, 74, 255);

        // --- Rich-Text Hex Tags (TMP <color=...>) ---
        public const string HexGoldPrimary = "#E89B3C";
        public const string HexGoldDark = "#A86420";
        public const string HexGoldMuted = "#9E7B4F";
        public const string HexTextWarm = "#F5D6A8";
        public const string HexCyan = "#38BDF8";
        public const string HexEmerald = "#34D399";
        public const string HexOnlineGreen = "#7CFF8A";
        public const string HexWarningAmber = "#FFB020";
        public const string HexAlertRed = "#FF4D2E";
        public const string HexErrorSoft = "#FF6B4A";
    }
}
