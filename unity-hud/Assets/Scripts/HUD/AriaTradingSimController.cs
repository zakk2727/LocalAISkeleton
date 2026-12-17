using System;
using System.Collections;
using System.Collections.Generic;
using System.Text;
using TMPro;
using UnityEngine;
using UnityEngine.Networking;
using UnityEngine.UI;

namespace ARIA.HUD
{
    public class AriaTradingSimController : MonoBehaviour
    {
        [Serializable]
        public class SimAsset
        {
            public string symbol;
            public float price;
            public float openPrice;
            public float shares;
            public float avgCost;
            public List<float> history = new List<float>();
        }

        [Serializable]
        private class OrderRequestPayload
        {
            public string symbol;
            public string side;
            public float qty;
            public string order_type = "MARKET";
            public string rationale = "Manual HUD order";
        }

        [Header("References")]
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;
        [SerializeField] private AriaHudFeatureManager featureManager;

        [Header("Backend Sync")]
        [SerializeField] private string backendBaseUrl = "http://localhost:8001";
        [SerializeField] private float pollIntervalSeconds = 5.0f;

        private float _cash = 25000f;
        private float _totalEquity = 25000f;
        private float _unrealizedPnl = 0f;
        private string _selectedSymbol = "NVDA";
        private bool _isBuySide = true;
        private bool _isSyncing = false;

        private readonly List<SimAsset> _assets = new List<SimAsset>();
        private readonly Dictionary<string, TextMeshProUGUI> _rowLabels = new Dictionary<string, TextMeshProUGUI>();
        private readonly List<Image> _chartBars = new List<Image>();

        private TextMeshProUGUI _telemetryBanner;
        private TextMeshProUGUI _selectedSymbolTitle;
        private TextMeshProUGUI _sideToggleLabel;
        private TextMeshProUGUI _syncStatusLabel;
        private TextMeshProUGUI _mcpLogText;
        private TMP_InputField _qtyInput;

        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (featureManager == null) featureManager = GetComponent<AriaHudFeatureManager>();

            SeedWatchlist();

            if (panelsBuilder != null && panelsBuilder.TradingWindowBody != null)
            {
                BuildTradingTerminalUI(panelsBuilder.TradingWindowBody);
                RefreshAllUI();
                StartCoroutine(InitialLoadAndPollRoutine());
            }
        }

        private void SeedWatchlist()
        {
            AddAsset("NVDA", 138.40f);
            AddAsset("AAPL", 228.15f);
            AddAsset("TSLA", 249.80f);
            AddAsset("MSFT", 422.60f);
            AddAsset("SPY", 584.20f);
            AddAsset("BTC-USD", 94250.00f);
        }

        private void AddAsset(string sym, float seedPrice)
        {
            var a = new SimAsset { symbol = sym, price = seedPrice, openPrice = seedPrice, shares = 0f, avgCost = 0f };
            a.history.Add(seedPrice);
            _assets.Add(a);
        }

        private void BuildTradingTerminalUI(RectTransform body)
        {
            // 1. Top Telemetry Strip
            var topBar = CreateBox(body, "TelemetryStrip", AriaHudTheme.HeaderBg,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(12f, -48f), new Vector2(-12f, -10f));
            _telemetryBanner = CreateText(topBar, "TelemetryText", 12f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            _telemetryBanner.rectTransform.offsetMin = new Vector2(12f, 0f);
            _telemetryBanner.rectTransform.offsetMax = new Vector2(-190f, 0f);

            var syncBtn = panelsBuilder.CreateButton(topBar, "SyncNowBtn", "[RH MCP // SYNC]",
                new Vector2(1f, 0.5f), new Vector2(-8f, 0f), new Vector2(172f, 26f));
            syncBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            _syncStatusLabel = syncBtn.GetComponentInChildren<TextMeshProUGUI>();
            syncBtn.onClick.AddListener(() => StartCoroutine(FetchAccountAndQuotes()));

            // 2. Left Pane: Positions / Watchlist + Live Price Chart
            var leftPane = CreateBox(body, "LeftMarketPane", AriaHudTheme.PanelBg,
                new Vector2(0f, 0f), new Vector2(0.62f, 1f), new Vector2(12f, 12f), new Vector2(-6f, -56f));

            var listHeader = CreateText(leftPane, "ListHeader", 11f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldSecondary);
            listHeader.rectTransform.anchorMin = new Vector2(0f, 1f);
            listHeader.rectTransform.anchorMax = new Vector2(1f, 1f);
            listHeader.rectTransform.offsetMin = new Vector2(12f, -28f);
            listHeader.rectTransform.offsetMax = new Vector2(-12f, -4f);
            listHeader.text = "SYMBOL        RH QUOTE        AVG COST     SHARES       MKT VALUE";

            panelsBuilder.CreateScrollArea(leftPane, new Vector2(8f, 195f), new Vector2(-8f, -32f), out RectTransform listContent);
            foreach (var asset in _assets)
            {
                string sym = asset.symbol;
                var rowBtn = panelsBuilder.CreateButton(listContent, $"Row_{sym}", "", Vector2.zero, Vector2.zero, new Vector2(0f, 34f));
                var le = rowBtn.gameObject.AddComponent<LayoutElement>();
                le.minHeight = 34f;
                le.preferredHeight = 34f;

                var txt = rowBtn.GetComponentInChildren<TextMeshProUGUI>();
                txt.alignment = TextAlignmentOptions.MidlineLeft;
                txt.fontSize = 11.5f;
                txt.rectTransform.offsetMin = new Vector2(10f, 0f);
                txt.rectTransform.offsetMax = new Vector2(-10f, 0f);
                _rowLabels[sym] = txt;

                rowBtn.onClick.AddListener(() => SelectSymbol(sym));
            }

            // Bottom of Left Pane: Price History Bars
            var chartBox = CreateBox(leftPane, "ChartBox", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 0f), new Vector2(1f, 0f), new Vector2(10f, 10f), new Vector2(-10f, 185f));

            _selectedSymbolTitle = CreateText(chartBox, "ChartTitle", 11.5f, FontStyles.Bold, TextAlignmentOptions.TopLeft, AriaHudTheme.GoldPrimary);
            _selectedSymbolTitle.rectTransform.offsetMin = new Vector2(10f, 8f);
            _selectedSymbolTitle.rectTransform.offsetMax = new Vector2(-10f, -8f);

            var barsHolder = new GameObject("Bars", typeof(RectTransform), typeof(HorizontalLayoutGroup));
            barsHolder.transform.SetParent(chartBox, false);
            var bhRt = barsHolder.GetComponent<RectTransform>();
            bhRt.anchorMin = Vector2.zero;
            bhRt.anchorMax = Vector2.one;
            bhRt.offsetMin = new Vector2(12f, 12f);
            bhRt.offsetMax = new Vector2(-12f, -32f);
            var hlg = barsHolder.GetComponent<HorizontalLayoutGroup>();
            hlg.spacing = 4f;
            hlg.childControlWidth = true;
            hlg.childControlHeight = false;
            hlg.childForceExpandWidth = true;
            hlg.childAlignment = TextAnchor.LowerCenter;

            for (int i = 0; i < 25; i++)
            {
                var barGo = new GameObject($"Bar_{i}", typeof(RectTransform), typeof(Image));
                barGo.transform.SetParent(barsHolder.transform, false);
                var img = barGo.GetComponent<Image>();
                img.color = AriaHudTheme.GoldPrimary;
                _chartBars.Add(img);
            }

            // 3. Right Pane: Order Ticket + Postgres MCP Execution Log
            var rightPane = CreateBox(body, "RightExecutionPane", AriaHudTheme.PanelBg,
                new Vector2(0.62f, 0f), new Vector2(1f, 1f), new Vector2(6f, 12f), new Vector2(-12f, -56f));

            var ticketBox = CreateBox(rightPane, "OrderTicket", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(10f, -210f), new Vector2(-10f, -10f));

            var sideBtn = panelsBuilder.CreateButton(ticketBox, "SideToggleBtn", "SIDE: BUY",
                new Vector2(0.5f, 1f), new Vector2(0f, -12f), new Vector2(330f, 30f));
            sideBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            _sideToggleLabel = sideBtn.GetComponentInChildren<TextMeshProUGUI>();
            sideBtn.onClick.AddListener(ToggleOrderSide);

            _qtyInput = CreateInputField(ticketBox, "QtyInput", "1",
                new Vector2(0.5f, 1f), new Vector2(0f, -52f), new Vector2(330f, 32f));

            var execBtn = panelsBuilder.CreateButton(ticketBox, "ExecuteOrderBtn", "EXECUTE SIMULATED ORDER",
                new Vector2(0.5f, 1f), new Vector2(0f, -96f), new Vector2(330f, 34f));
            execBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            execBtn.onClick.AddListener(ExecuteManualOrder);

            var quickSellAllBtn = panelsBuilder.CreateButton(ticketBox, "FlattenBtn", "FLATTEN SELECTED POSITION",
                new Vector2(0.5f, 1f), new Vector2(0f, -140f), new Vector2(330f, 28f));
            quickSellAllBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            quickSellAllBtn.GetComponent<Image>().color = AriaHudTheme.DangerBg;
            quickSellAllBtn.onClick.AddListener(FlattenSelectedPosition);

            var logBox = CreateBox(rightPane, "McpLogBox", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 0f), new Vector2(1f, 1f), new Vector2(10f, 10f), new Vector2(-10f, -220f));

            panelsBuilder.CreateScrollArea(logBox, new Vector2(8f, 8f), new Vector2(-8f, -8f), out RectTransform logContent);
            _mcpLogText = CreateText(logContent, "McpLogText", 10.5f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
            _mcpLogText.textWrappingMode = TextWrappingModes.Normal;
            _mcpLogText.richText = true;
            _mcpLogText.text = "<color=#F5B841>[MCP // INIT] Connecting to Robinhood Paper Sandbox...\n";
        }

        // --- Backend Sync & WebSocket Event Handlers ---

        private IEnumerator InitialLoadAndPollRoutine()
        {
            yield return FetchAccountAndQuotes();
            yield return FetchOrderHistory();

            while (true)
            {
                yield return new WaitForSecondsRealtime(pollIntervalSeconds);
                // Only poll live quotes when Sector 04 window is expanded
                bool windowOpen = panelsBuilder != null && panelsBuilder.TradingWindowBody != null &&
                                  panelsBuilder.TradingWindowBody.gameObject.activeInHierarchy;
                if (windowOpen && !_isSyncing)
                {
                    yield return FetchAccountAndQuotes();
                }
            }
        }

        public void OnRemoteSimTrade(string symbol, string side, float qty, float fillPrice, string source, string rationale)
        {
            string tag = side.Equals("BUY", StringComparison.OrdinalIgnoreCase)
                ? "<color=#5CE08A>BUY</color>"
                : "<color=#E06055>SELL</color>";
            string note = string.IsNullOrEmpty(rationale) ? "" : $"\n   <color=#C9963B>Thesis:</color> {rationale}";
            AppendLog($"<color=#F5B841>[{source} // sim_place_order]</color> {tag} {qty:0.##} {symbol} @ ${fillPrice:N2}{note}");
            StartCoroutine(FetchAccountAndQuotes());
        }

        private IEnumerator FetchAccountAndQuotes()
        {
            _isSyncing = true;
            if (_syncStatusLabel != null) _syncStatusLabel.text = "[RH MCP // SYNCING...]";

            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/account?watchlist=NVDA,AAPL,TSLA,MSFT,SPY,BTC-USD";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    ParseAccountJson(req.downloadHandler.text);
                    RefreshAllUI();
                }
            }

            if (_syncStatusLabel != null) _syncStatusLabel.text = "[RH MCP // LIVE]";
            _isSyncing = false;
        }

        private IEnumerator FetchOrderHistory()
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/orders?limit=12";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    string json = req.downloadHandler.text;
                    AppendLog("<color=#F5B841>[POSTGRES // SYNC]</color> Loaded persisted paper ledger.");
                    int idx = 0;
                    int shown = 0;
                    while ((idx = json.IndexOf("\"symbol\":", idx, StringComparison.Ordinal)) >= 0 && shown < 5)
                    {
                        string sym = ExtractStringField(json, idx, "symbol");
                        string side = ExtractStringField(json, idx, "side");
                        float qty = ExtractFloatField(json, idx, "qty");
                        float px = ExtractFloatField(json, idx, "fill_price");
                        string src = ExtractStringField(json, idx, "source");
                        if (!string.IsNullOrEmpty(sym))
                        {
                            string tag = side == "BUY" ? "<color=#5CE08A>BUY</color>" : "<color=#E06055>SELL</color>";
                            AppendLog($"   • [{src}] {tag} {qty:0.##} {sym} @ ${px:N2}");
                            shown++;
                        }
                        idx += 10;
                    }
                }
            }
        }

        private IEnumerator SubmitOrderToBackend(string symbol, string side, float qty, string rationale)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/order";
            var payload = new OrderRequestPayload { symbol = symbol, side = side, qty = qty, rationale = rationale };
            string bodyJson = JsonUtility.ToJson(payload);

            using (UnityWebRequest req = new UnityWebRequest(url, "POST"))
            {
                req.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(bodyJson));
                req.downloadHandler = new DownloadHandlerBuffer();
                req.SetRequestHeader("Content-Type", "application/json");
                yield return req.SendWebRequest();

                if (req.result == UnityWebRequest.Result.Success)
                {
                    string resp = req.downloadHandler.text;
                    if (resp.Contains("SIM_FILLED"))
                    {
                        float fillPx = ExtractFloatField(resp, 0, "fill_price");
                        string tag = side == "BUY" ? "<color=#5CE08A>BUY</color>" : "<color=#E06055>SELL</color>";
                        AppendLog($"<color=#F5B841>[MANUAL-HUD // FILLED]</color> {tag} {qty:0.##} {symbol} @ ${fillPx:N2}");
                        yield return FetchAccountAndQuotes();
                    }
                    else
                    {
                        string reason = ExtractStringField(resp, 0, "reason");
                        AppendLog($"<color=#E06055>[REJECTED]</color> {reason}");
                    }
                }
                else
                {
                    AppendLog($"<color=#E06055>[HTTP ERROR]</color> {req.error}");
                }
            }
        }

        private void ParseAccountJson(string json)
        {
            float cash = ExtractFloatField(json, 0, "cash_balance");
            float equity = ExtractFloatField(json, 0, "total_equity");
            float unrealized = ExtractFloatField(json, 0, "unrealized_pnl");
            if (cash >= 0f) _cash = cash;
            if (equity > 0f) _totalEquity = equity;
            _unrealizedPnl = unrealized;

            // Reset shares before applying current Postgres positions
            foreach (var a in _assets)
            {
                a.shares = 0f;
                a.avgCost = 0f;
            }

            // Update quotes from "quotes": { "NVDA": { "price": ... } }
            int quotesIdx = json.IndexOf("\"quotes\":", StringComparison.Ordinal);
            if (quotesIdx >= 0)
            {
                foreach (var a in _assets)
                {
                    int symIdx = json.IndexOf($"\"{a.symbol}\":", quotesIdx, StringComparison.Ordinal);
                    if (symIdx >= 0)
                    {
                        float px = ExtractFloatField(json, symIdx, "price");
                        if (px > 0f)
                        {
                            a.price = px;
                            a.history.Add(px);
                            if (a.history.Count > 25) a.history.RemoveAt(0);
                        }
                    }
                }
            }

            // Update open positions from "positions": [ ... ]
            int posIdx = json.IndexOf("\"positions\":", StringComparison.Ordinal);
            int endPosIdx = quotesIdx > posIdx ? quotesIdx : json.Length;
            if (posIdx >= 0)
            {
                int cursor = posIdx;
                while (cursor < endPosIdx && (cursor = json.IndexOf("\"symbol\":", cursor, StringComparison.Ordinal)) >= 0 && cursor < endPosIdx)
                {
                    string sym = ExtractStringField(json, cursor, "symbol");
                    float shares = ExtractFloatField(json, cursor, "shares");
                    float avg = ExtractFloatField(json, cursor, "avg_cost");
                    float lastPx = ExtractFloatField(json, cursor, "last_price");

                    var asset = _assets.Find(x => x.symbol == sym);
                    if (asset == null && !string.IsNullOrEmpty(sym))
                    {
                        AddAsset(sym, lastPx > 0f ? lastPx : avg);
                        asset = _assets[_assets.Count - 1];
                    }
                    if (asset != null)
                    {
                        asset.shares = shares;
                        asset.avgCost = avg;
                        if (lastPx > 0f) asset.price = lastPx;
                    }
                    cursor += 12;
                }
            }
        }

        private void ExecuteManualOrder()
        {
            if (!float.TryParse(_qtyInput.text, out float qty) || qty <= 0f) qty = 1f;
            StartCoroutine(SubmitOrderToBackend(_selectedSymbol, _isBuySide ? "BUY" : "SELL", qty, "Manual HUD execution"));
        }

        private void FlattenSelectedPosition()
        {
            var asset = _assets.Find(a => a.symbol == _selectedSymbol);
            if (asset != null && asset.shares > 0f)
                StartCoroutine(SubmitOrderToBackend(_selectedSymbol, "SELL", asset.shares, "Flatten position via HUD"));
        }

        private void SelectSymbol(string symbol)
        {
            _selectedSymbol = symbol;
            RefreshAllUI();
        }

        private void ToggleOrderSide()
        {
            _isBuySide = !_isBuySide;
            _sideToggleLabel.text = _isBuySide ? "SIDE: BUY" : "SIDE: SELL";
        }

        private void RefreshAllUI()
        {
            foreach (var a in _assets)
            {
                float mktVal = a.shares * a.price;
                if (_rowLabels.TryGetValue(a.symbol, out var lbl))
                {
                    string marker = a.symbol == _selectedSymbol ? "> " : "  ";
                    string avgStr = a.shares > 0f ? $"${a.avgCost,8:N2}" : "      --";
                    lbl.text = $"{marker}{a.symbol,-9} ${a.price,9:N2}   {avgStr}   {a.shares,6:0.##}   ${mktVal,9:N2}";
                }
            }

            string pnlColor = _unrealizedPnl >= 0f ? "#5CE08A" : "#E06055";
            _telemetryBanner.text = $"EQUITY: ${_totalEquity:N2}   |   BUYING POWER: ${_cash:N2}   |   UNREALIZED P&L: <color={pnlColor}>{_unrealizedPnl:+$#,##0.00;-$#,##0.00;$0.00}</color>";

            var selected = _assets.Find(a => a.symbol == _selectedSymbol);
            if (selected != null)
            {
                _selectedSymbolTitle.text = $"{selected.symbol} // ROBINHOOD MCP QUOTE (${selected.price:N2})";
                float min = float.MaxValue, max = float.MinValue;
                foreach (float v in selected.history) { if (v < min) min = v; if (v > max) max = v; }
                float range = Mathf.Max(0.01f, max - min);

                int offset = Mathf.Max(0, _chartBars.Count - selected.history.Count);
                for (int i = 0; i < _chartBars.Count; i++)
                {
                    int histIdx = i - offset;
                    if (histIdx < 0 || histIdx >= selected.history.Count)
                    {
                        _chartBars[i].rectTransform.sizeDelta = new Vector2(0f, 8f);
                        _chartBars[i].color = new Color32(120, 90, 40, 90);
                    }
                    else
                    {
                        float val = selected.history[histIdx];
                        float norm = Mathf.Clamp01((val - min) / range);
                        _chartBars[i].rectTransform.sizeDelta = new Vector2(0f, Mathf.Lerp(16f, 128f, norm));
                        _chartBars[i].color = AriaHudTheme.GoldPrimary;
                    }
                }
            }
        }

        private void AppendLog(string line)
        {
            if (_mcpLogText == null) return;
            _mcpLogText.text += line + "\n";
            if (_mcpLogText.text.Length > 4000)
                _mcpLogText.text = _mcpLogText.text.Substring(_mcpLogText.text.Length - 3200);
        }

        // --- Lightweight JSON Field Extractors ---

        private static float ExtractFloatField(string json, int startIdx, string key)
        {
            int k = json.IndexOf($"\"{key}\":", startIdx, StringComparison.Ordinal);
            if (k < 0) return 0f;
            int valStart = k + key.Length + 3;
            while (valStart < json.Length && (json[valStart] == ' ' || json[valStart] == '"')) valStart++;
            int valEnd = valStart;
            while (valEnd < json.Length && (char.IsDigit(json[valEnd]) || json[valEnd] == '.' || json[valEnd] == '-')) valEnd++;
            if (valEnd > valStart && float.TryParse(json.Substring(valStart, valEnd - valStart), out float res))
                return res;
            return 0f;
        }

        private static string ExtractStringField(string json, int startIdx, string key)
        {
            int k = json.IndexOf($"\"{key}\":", startIdx, StringComparison.Ordinal);
            if (k < 0) return string.Empty;
            int q1 = json.IndexOf('"', k + key.Length + 3);
            if (q1 < 0) return string.Empty;
            int q2 = json.IndexOf('"', q1 + 1);
            if (q2 < 0) return string.Empty;
            return json.Substring(q1 + 1, q2 - q1 - 1);
        }

        // --- UI Helpers ---

        private RectTransform CreateBox(Transform parent, string name, Color32 bg, Vector2 aMin, Vector2 aMax, Vector2 oMin, Vector2 oMax)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(Outline));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = aMin;
            rt.anchorMax = aMax;
            rt.offsetMin = oMin;
            rt.offsetMax = oMax;
            go.GetComponent<Image>().color = bg;
            var ol = go.GetComponent<Outline>();
            ol.effectColor = AriaHudTheme.GoldBorder;
            ol.effectDistance = new Vector2(1f, -1f);
            return rt;
        }

        private TextMeshProUGUI CreateText(Transform parent, string name, float size, FontStyles style, TextAlignmentOptions align, Color32 color)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(TextMeshProUGUI));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            var tmp = go.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = size;
            tmp.fontStyle = style;
            tmp.alignment = align;
            tmp.color = color;
            return tmp;
        }

        private TMP_InputField CreateInputField(Transform parent, string name, string defaultVal, Vector2 anchor, Vector2 pos, Vector2 size)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(TMP_InputField), typeof(Outline));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = new Vector2(0.5f, 1f);
            rt.anchoredPosition = pos;
            rt.sizeDelta = size;
            go.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            go.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorderBright;

            var textArea = new GameObject("TextArea", typeof(RectTransform), typeof(RectMask2D));
            textArea.transform.SetParent(go.transform, false);
            var taRt = textArea.GetComponent<RectTransform>();
            taRt.anchorMin = Vector2.zero;
            taRt.anchorMax = Vector2.one;
            taRt.offsetMin = new Vector2(10f, 4f);
            taRt.offsetMax = new Vector2(-10f, -4f);

            var txt = CreateText(textArea.transform, "Text", 12f, FontStyles.Bold, TextAlignmentOptions.Center, AriaHudTheme.GoldPrimary);
            var input = go.GetComponent<TMP_InputField>();
            input.textViewport = taRt;
            input.textComponent = txt;
            input.contentType = TMP_InputField.ContentType.DecimalNumber;
            input.text = defaultVal;
            return input;
        }
    }
}