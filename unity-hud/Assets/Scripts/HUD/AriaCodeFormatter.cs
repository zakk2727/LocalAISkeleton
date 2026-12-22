using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;

namespace ARIA.HUD
{
    public static class AriaCodeFormatter
    {
        private static readonly Regex CsKeywordRx = new Regex(
            @"\b(using|namespace|public|private|protected|internal|static|readonly|const|class|struct|interface|enum|void|async|await|return|if|else|for|foreach|while|switch|case|break|continue|new|var|string|int|float|double|bool|byte|null|true|false|this|base|out|ref|override|virtual|partial|get|set)\b",
            RegexOptions.Compiled);

        private static readonly Regex PyKeywordRx = new Regex(
            @"\b(import|from|as|def|class|async|await|return|if|elif|else|for|while|try|except|finally|with|raise|yield|lambda|pass|break|continue|in|is|not|and|or|None|True|False|self|cls)\b",
            RegexOptions.Compiled);

        private static readonly Regex SqlKeywordRx = new Regex(
            @"\b(SELECT|FROM|WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|CROSS|ON|GROUP|BY|ORDER|HAVING|LIMIT|OFFSET|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|ALTER|DROP|TABLE|VIEW|INDEX|TRIGGER|FUNCTION|PROCEDURE|AS|AND|OR|NOT|IN|IS|NULL|TRUE|FALSE|CASE|WHEN|THEN|ELSE|END|DISTINCT|UNION|ALL|EXISTS|BETWEEN|LIKE|ILIKE|WITH|RECURSIVE|PRIMARY|KEY|FOREIGN|REFERENCES|CONSTRAINT|DEFAULT|UNIQUE|CHECK|BEGIN|COMMIT|ROLLBACK|COALESCE|NULLIF|CAST|OVER|PARTITION|ROW_NUMBER|RANK|DENSE_RANK|LAG|LEAD)\b",
            RegexOptions.Compiled | RegexOptions.IgnoreCase);

        private static readonly Regex JsonKeyRx = new Regex(
            "\"([^\"\\\\]|\\\\.)*\"(?=\\s*:)",
            RegexOptions.Compiled);

        private static readonly Regex JsonBoolNullRx = new Regex(
            @"\b(true|false|null)\b",
            RegexOptions.Compiled);

        private static readonly Regex NumberRx = new Regex(@"\b\d+(\.\d+)?f?\b", RegexOptions.Compiled);

        public static string EscapeTmp(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return string.Empty;
            // Zero-width space after '<' prevents TextMeshPro from parsing C# generics as rich-text tags
            return raw.Replace("<", "<\u200B");
        }

        public static string Format(string filePath, string rawText, bool isDiff = false)
        {
            if (string.IsNullOrEmpty(rawText)) return string.Empty;
            string ext = Path.GetExtension(filePath ?? "").ToLowerInvariant();

            string workingText = rawText.Replace("\r\n", "\n");
            if (ext == ".json" && !isDiff)
            {
                workingText = PrettyPrintJson(workingText);
            }

            string[] lines = workingText.Split('\n');
            var sb = new StringBuilder(rawText.Length + lines.Length * 24);

            for (int i = 0; i < lines.Length; i++)
            {
                string line = lines[i];
                string lineNum = $"<color={AriaHudTheme.HexGoldMuted}>{i + 1,4} │ </color>";

                if (isDiff)
                {
                    if (line.StartsWith("+"))
                    {
                        sb.Append(lineNum).Append($"<color={AriaHudTheme.HexEmerald}>").Append(EscapeTmp(line)).Append("</color>\n");
                        continue;
                    }
                    if (line.StartsWith("-"))
                    {
                        sb.Append(lineNum).Append($"<color={AriaHudTheme.HexAlertRed}>").Append(EscapeTmp(line)).Append("</color>\n");
                        continue;
                    }
                }

                string highlighted = ext switch
                {
                    ".cs" => HighlightCSharpLine(line),
                    ".py" => HighlightPythonLine(line),
                    ".md" => HighlightMarkdownLine(line),
                    ".sql" => HighlightSqlLine(line),
                    ".json" => HighlightJsonLine(line),
                    _ => EscapeTmp(line)
                };

                sb.Append(lineNum).Append(highlighted).Append('\n');
            }
            return sb.ToString();
        }

        private static string HighlightCSharpLine(string line)
        {
            string trimmed = line.TrimStart();
            if (trimmed.StartsWith("//"))
                return $"<color={AriaHudTheme.HexGoldMuted}>{EscapeTmp(line)}</color>";

            string escaped = EscapeTmp(line);
            escaped = NumberRx.Replace(escaped, m => $"<color={AriaHudTheme.HexEmerald}>{m.Value}</color>");
            escaped = CsKeywordRx.Replace(escaped, m => $"<color={AriaHudTheme.HexCyan}>{m.Value}</color>");
            return escaped;
        }

        private static string HighlightPythonLine(string line)
        {
            string trimmed = line.TrimStart();
            if (trimmed.StartsWith("#"))
                return $"<color={AriaHudTheme.HexGoldMuted}>{EscapeTmp(line)}</color>";
            if (trimmed.StartsWith("@"))
                return $"<color={AriaHudTheme.HexWarningAmber}>{EscapeTmp(line)}</color>";

            string escaped = EscapeTmp(line);
            escaped = NumberRx.Replace(escaped, m => $"<color={AriaHudTheme.HexEmerald}>{m.Value}</color>");
            escaped = PyKeywordRx.Replace(escaped, m => $"<color={AriaHudTheme.HexCyan}>{m.Value}</color>");
            return escaped;
        }

        private static string HighlightMarkdownLine(string line)
        {
            string trimmed = line.TrimStart();
            string escaped = EscapeTmp(line);
            if (trimmed.StartsWith("#"))
                return $"<color={AriaHudTheme.HexGoldPrimary}><b>{escaped}</b></color>";
            if (trimmed.StartsWith("```"))
                return $"<color={AriaHudTheme.HexCyan}>{escaped}</color>";
            if (trimmed.StartsWith("- ") || trimmed.StartsWith("* "))
                return $"<color={AriaHudTheme.HexWarningAmber}>{escaped}</color>";
            return escaped;
        }

        private static string HighlightSqlLine(string line)
        {
            string trimmed = line.TrimStart();
            if (trimmed.StartsWith("--"))
                return $"<color={AriaHudTheme.HexGoldMuted}>{EscapeTmp(line)}</color>";

            string escaped = EscapeTmp(line);
            escaped = NumberRx.Replace(escaped, m => $"<color={AriaHudTheme.HexEmerald}>{m.Value}</color>");
            escaped = SqlKeywordRx.Replace(escaped, m => $"<color={AriaHudTheme.HexCyan}>{m.Value}</color>");
            return escaped;
        }

        private static string HighlightJsonLine(string line)
        {
            string escaped = EscapeTmp(line);
            escaped = NumberRx.Replace(escaped, m => $"<color={AriaHudTheme.HexEmerald}>{m.Value}</color>");
            escaped = JsonBoolNullRx.Replace(escaped, m => $"<color={AriaHudTheme.HexWarningAmber}>{m.Value}</color>");
            escaped = JsonKeyRx.Replace(escaped, m => $"<color={AriaHudTheme.HexCyan}>{m.Value}</color>");
            return escaped;
        }

        private static string PrettyPrintJson(string json)
        {
            if (string.IsNullOrWhiteSpace(json)) return json;
            var sb = new StringBuilder(json.Length * 2);
            int indent = 0;
            bool inQuotes = false;

            for (int i = 0; i < json.Length; i++)
            {
                char ch = json[i];
                if (ch == '"' && (i == 0 || json[i - 1] != '\\'))
                {
                    inQuotes = !inQuotes;
                    sb.Append(ch);
                    continue;
                }

                if (inQuotes)
                {
                    sb.Append(ch);
                    continue;
                }

                switch (ch)
                {
                    case '{':
                    case '[':
                        sb.Append(ch);
                        // Check if empty {} or []
                        int nextNonSpace = i + 1;
                        while (nextNonSpace < json.Length && char.IsWhiteSpace(json[nextNonSpace])) nextNonSpace++;
                        if (nextNonSpace < json.Length && (json[nextNonSpace] == '}' || json[nextNonSpace] == ']'))
                        {
                            sb.Append(json[nextNonSpace]);
                            i = nextNonSpace;
                        }
                        else
                        {
                            indent++;
                            sb.Append('\n').Append(' ', indent * 2);
                        }
                        break;

                    case '}':
                    case ']':
                        indent = System.Math.Max(0, indent - 1);
                        sb.Append('\n').Append(' ', indent * 2).Append(ch);
                        break;

                    case ',':
                        sb.Append(ch).Append('\n').Append(' ', indent * 2);
                        break;

                    case ':':
                        sb.Append(": ");
                        break;

                    default:
                        if (!char.IsWhiteSpace(ch))
                            sb.Append(ch);
                        break;
                }
            }
            return sb.ToString();
        }

        /// <summary>
        /// Splits formatted rich-text into line-aligned chunks under maxCharsPerBlock
        /// so no single TextMeshProUGUI ever exceeds Unity's 65,535 vertex limit.
        /// </summary>
        public static List<string> ChunkFormattedText(string formattedText, int maxCharsPerBlock = 6500)
        {
            var blocks = new List<string>();
            if (string.IsNullOrEmpty(formattedText))
            {
                blocks.Add(string.Empty);
                return blocks;
            }

            int start = 0;
            int len = formattedText.Length;
            while (start < len)
            {
                int remaining = len - start;
                if (remaining <= maxCharsPerBlock)
                {
                    blocks.Add(formattedText.Substring(start));
                    break;
                }

                int splitAt = formattedText.LastIndexOf('\n', start + maxCharsPerBlock, maxCharsPerBlock);
                if (splitAt <= start)
                    splitAt = start + maxCharsPerBlock;
                else
                    splitAt += 1; // include '\n'

                blocks.Add(formattedText.Substring(start, splitAt - start));
                start = splitAt;
            }
            return blocks;
        }
    }
}
