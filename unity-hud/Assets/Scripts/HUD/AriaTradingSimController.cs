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
        private class RhWatchlistInfo
        {
            public string list_id;
            public string display_name;
            public string owner_type;
            public List<string> symbols = new List<string>();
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

        [Serializable]
        private class WatchlistRequestPayload
        {
            public string list_id;
            public string action;
            public string symbol;
        }

        [Header("References")]
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;
        [SerializeField] private AriaHudFeatureManager featureManager;

        [Header("Backend Sync")]
        [SerializeField] private string backendBaseUrl = "http://localhost:8001";
        [SerializeField] private float pollIntervalSeconds = 5.0f;

        private float _cash = 1000f;
        private float _eqCash = 1000f;
        private float _crCash = 1000f;
        private float _totalEquity = 1000f;
        private float _unrealizedPnl = 0f;

        private string _selectedSymbol = "NVDA";
        private string _selectedRange = "1D";
        private string _ledgerExecutorFilter = "";
        private bool _isBuySide = true;
        private bool _isSyncing = false;
        private int _activeWatchlistIndex = 0;
        private int _activeTabIndex = 0;

        private readonly List<SimAsset> _assets = new List<SimAsset>();
        private readonly List<RhWatchlistInfo> _watchlists = new List<RhWatchlistInfo>();
        private readonly Dictionary<string, TextMeshProUGUI> _rowLabels = new Dictionary<string, TextMeshProUGUI>();
        private readonly Dictionary<string, Button> _rangeButtons = new Dictionary<string, Button>();

        private readonly List<RectTransform> _tabBodies = new List<RectTransform>();
        private readonly List<Button> _tabButtons = new List<Button>();

        private RectTransform _watchlistContent;
        private TMP_Dropdown _watchlistDropdown;
        private TMP_InputField _tickerInput;
        private Button _addTickerBtn;
        private Button _remTickerBtn;

        private TextMeshProUGUI _telemetryBanner;
        private TextMeshProUGUI _selectedSymbolTitle;
        private TextMeshProUGUI _sideToggleLabel;
        private TextMeshProUGUI _syncStatusLabel;
        private TextMeshProUGUI _mcpLogText;
        private TMP_InputField _qtyInput;

        // Analytics Tab UI
        private TextMeshProUGUI _analyticsKpiText;
        private TextMeshProUGUI _analyticsBreakdownText;

        // Scanner Tab UI
        private TextMeshProUGUI _scannerTableText;

        // Order Ledger Tab UI
        private TextMeshProUGUI _ledgerTableText;

        private HudLineChartGraphic _lineChart;
        private RectTransform _latestTickBadgeRt;
        private TextMeshProUGUI _latestTickBadgeText;

        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (featureManager == null) featureManager = GetComponent<AriaHudFeatureManager>();

            _watchlists.Add(new RhWatchlistInfo
            {
                list_id = "local_postgres",
                display_name = "SANDBOX // POSTGRES",
                owner_type = "custom",
                symbols = new List<string> { "NVDA", "AAPL", "TSLA", "MSFT", "SPY", "BTC-USD" }
            });

            foreach (string sym in _watchlists[0].symbols)
                AddAsset(sym, 100f);

            if (panelsBuilder != null)
            {
                if (panelsBuilder.IsLeftAdminBuilt)
                    InitializeTradingWindow();
                else
                    panelsBuilder.OnLeftAdminBuilt += InitializeTradingWindow;
            }
        }

        private void OnDestroy()
        {
            if (panelsBuilder != null)
                panelsBuilder.OnLeftAdminBuilt -= InitializeTradingWindow;
        }

        private void InitializeTradingWindow()
        {
            if (panelsBuilder == null || panelsBuilder.TradingWindowBody == null) return;

            BuildTradingTerminalUI(panelsBuilder.TradingWindowBody);
            foreach (var asset in _assets)
                EnsureAssetRow(asset.symbol);

            UpdateRangeButtonHighlight();
            RefreshAllUI();
            StartCoroutine(InitialLoadAndPollRoutine());
        }

        /*
        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (featureManager == null) featureManager = GetComponent<AriaHudFeatureManager>();

            _watchlists.Add(new RhWatchlistInfo
            {
                list_id = "local_postgres",
                display_name = "SANDBOX // POSTGRES",
                owner_type = "custom",
                symbols = new List<string> { "NVDA", "AAPL", "TSLA", "MSFT", "SPY", "BTC-USD" }
            });

            foreach (string sym in _watchlists[0].symbols)
                AddAsset(sym, 100f);

            if (panelsBuilder != null && panelsBuilder.TradingWindowBody != null)
            {
                BuildTradingTerminalUI(panelsBuilder.TradingWindowBody);
                foreach (var asset in _assets)
                    EnsureAssetRow(asset.symbol);

                UpdateRangeButtonHighlight();
                RefreshAllUI();
                StartCoroutine(InitialLoadAndPollRoutine());
            }
        }
        */

        private void AddAsset(string sym, float seedPrice)
        {
            if (_assets.Exists(a => a.symbol == sym)) return;
            var a = new SimAsset { symbol = sym, price = seedPrice, openPrice = seedPrice, shares = 0f, avgCost = 0f };
            _assets.Add(a);
        }

        private void BuildTradingTerminalUI(RectTransform body)
        {
            // 1. Top Telemetry Strip
            var topBar = CreateBox(body, "TelemetryStrip", AriaHudTheme.HeaderBg, new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(12f, -48f), new Vector2(-12f, -10f));
            _telemetryBanner = CreateText(topBar, "TelemetryText", 11.5f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            _telemetryBanner.rectTransform.offsetMin = new Vector2(12f, 0f);
            _telemetryBanner.rectTransform.offsetMax = new Vector2(-190f, 0f);

            var syncBtn = panelsBuilder.CreateButton(topBar, "SyncNowBtn", "[RH MCP // SYNC]", new Vector2(1f, 0.5f), new Vector2(-8f, 0f), new Vector2(172f, 26f));
            syncBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            _syncStatusLabel = syncBtn.GetComponentInChildren<TextMeshProUGUI>();
            syncBtn.onClick.AddListener(() =>
            {
                StartCoroutine(FetchAccountAndQuotes());
                if (_activeTabIndex == 1) StartCoroutine(FetchAnalytics());
                else if (_activeTabIndex == 2) StartCoroutine(FetchScanner());
                else if (_activeTabIndex == 3) StartCoroutine(FetchFullLedger(_ledgerExecutorFilter));
            });

            // 2. Navigation Tab Bar
            var tabBar = CreateBox(body, "TabBar", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(12f, -84f), new Vector2(-12f, -52f));

            string[] tabTitles = { "[TERMINAL]", "[ANALYTICS // P&L]", "[INDICATORS // SCANNER]", "[ORDER LEDGER]" };
            float tabWidth = 195f;
            for (int i = 0; i < tabTitles.Length; i++)
            {
                int idx = i;
                var tBtn = panelsBuilder.CreateButton(tabBar, $"TabBtn_{i}", tabTitles[i],
                    new Vector2(0f, 0.5f), new Vector2(6f + (i * (tabWidth + 6f)), 0f), new Vector2(tabWidth, 24f));
                tBtn.GetComponent<RectTransform>().pivot = new Vector2(0f, 0.5f);
                tBtn.GetComponentInChildren<TextMeshProUGUI>().fontSize = 10.5f;
                tBtn.onClick.AddListener(() => SwitchTab(idx));
                _tabButtons.Add(tBtn);
            }

            // 3. Tab Bodies
            var terminalRoot = CreateTabContainer(body, "Tab_Terminal");
            var analyticsRoot = CreateTabContainer(body, "Tab_Analytics");
            var scannerRoot = CreateTabContainer(body, "Tab_Scanner");
            var ledgerRoot = CreateTabContainer(body, "Tab_OrderLedger");

            _tabBodies.Add(terminalRoot);
            _tabBodies.Add(analyticsRoot);
            _tabBodies.Add(scannerRoot);
            _tabBodies.Add(ledgerRoot);

            BuildTerminalTab(terminalRoot);
            BuildAnalyticsTab(analyticsRoot);
            BuildScannerTab(scannerRoot);
            BuildOrderLedgerTab(ledgerRoot);
        }

        private RectTransform CreateTabContainer(RectTransform parent, string name)
        {
            var go = new GameObject(name, typeof(RectTransform));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            rt.offsetMin = new Vector2(12f, 12f);
            rt.offsetMax = new Vector2(-12f, -90f);
            return rt;
        }

        private void SwitchTab(int tabIndex)
        {
            _activeTabIndex = tabIndex;
            for (int i = 0; i < _tabBodies.Count; i++)
            {
                bool active = i == tabIndex;
                if (_tabBodies[i] != null) _tabBodies[i].gameObject.SetActive(active);
                if (i < _tabButtons.Count && _tabButtons[i] != null)
                {
                    _tabButtons[i].GetComponent<Image>().color = active
                        ? AriaHudTheme.GoldBorderDim
                        : AriaHudTheme.HeaderBg;
                }
            }

            if (tabIndex == 1) StartCoroutine(FetchAnalytics());
            else if (tabIndex == 2) StartCoroutine(FetchScanner());
            else if (tabIndex == 3) StartCoroutine(FetchFullLedger(_ledgerExecutorFilter));
        }

        // --- Tab 0: Terminal ---
        private void BuildTerminalTab(RectTransform root)
        {
            var leftPane = CreateBox(root, "LeftMarketPane", AriaHudTheme.PanelBg,
                new Vector2(0f, 0f), new Vector2(0.62f, 1f), Vector2.zero, new Vector2(-6f, 0f));

            _watchlistDropdown = CreateDropdown(leftPane, "WatchlistDropdown", new Vector2(0f, 1f), new Vector2(10f, -6f), new Vector2(236f, 24f));
            _watchlistDropdown.options = new List<TMP_Dropdown.OptionData> { new TMP_Dropdown.OptionData("SANDBOX // POSTGRES") };
            _watchlistDropdown.onValueChanged.AddListener(OnWatchlistSelected);

            _tickerInput = CreateInputField(leftPane, "WatchlistTickerInput", "", new Vector2(1f, 1f), new Vector2(-156f, -6f), new Vector2(88f, 24f), TMP_InputField.ContentType.Standard, "SYM...");
            _tickerInput.characterLimit = 12;

            _addTickerBtn = panelsBuilder.CreateButton(leftPane, "AddTickerBtn", "[+ ADD]", new Vector2(1f, 1f), new Vector2(-64f, -6f), new Vector2(54f, 24f));
            _addTickerBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 1f);
            _addTickerBtn.GetComponentInChildren<TextMeshProUGUI>().fontSize = 10f;
            _addTickerBtn.onClick.AddListener(() => SubmitWatchlistAction("add"));

            _remTickerBtn = panelsBuilder.CreateButton(leftPane, "RemTickerBtn", "[-]", new Vector2(1f, 1f), new Vector2(-10f, -6f), new Vector2(48f, 24f));
            _remTickerBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 1f);
            _remTickerBtn.GetComponent<Image>().color = AriaHudTheme.DangerBg;
            _remTickerBtn.GetComponentInChildren<TextMeshProUGUI>().fontSize = 10f;
            _remTickerBtn.onClick.AddListener(() => SubmitWatchlistAction("remove"));

            var listHeader = CreateText(leftPane, "ListHeader", 10f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldSecondary);
            listHeader.rectTransform.anchorMin = new Vector2(0f, 1f);
            listHeader.rectTransform.anchorMax = new Vector2(1f, 1f);
            listHeader.rectTransform.offsetMin = new Vector2(12f, -54f);
            listHeader.rectTransform.offsetMax = new Vector2(-12f, -34f);
            listHeader.text = "SYMBOL        RH QUOTE        AVG COST      SHARES       MKT VAL";

            panelsBuilder.CreateScrollArea(leftPane, new Vector2(8f, 200f), new Vector2(-8f, -56f), out RectTransform listContent);
            _watchlistContent = listContent;

            var chartBox = CreateBox(leftPane, "ChartBox", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 0f), new Vector2(1f, 0f), new Vector2(10f, 10f), new Vector2(-10f, 192f));

            _selectedSymbolTitle = CreateText(chartBox, "ChartTitle", 11f, FontStyles.Bold, TextAlignmentOptions.TopLeft, AriaHudTheme.GoldPrimary);
            _selectedSymbolTitle.rectTransform.offsetMin = new Vector2(10f, 8f);
            _selectedSymbolTitle.rectTransform.offsetMax = new Vector2(-215f, -8f);
            _selectedSymbolTitle.raycastTarget = false;

            var lineGo = new GameObject("LineChart", typeof(RectTransform), typeof(HudLineChartGraphic));
            lineGo.transform.SetParent(chartBox, false);
            var lcRt = lineGo.GetComponent<RectTransform>();
            lcRt.anchorMin = Vector2.zero;
            lcRt.anchorMax = Vector2.one;
            lcRt.offsetMin = new Vector2(8f, 8f);
            lcRt.offsetMax = new Vector2(-8f, -32f);
            _lineChart = lineGo.GetComponent<HudLineChartGraphic>();
            _lineChart.raycastTarget = false;

            var badgeGo = new GameObject("LatestTickBadge", typeof(RectTransform), typeof(Image), typeof(Outline));
            badgeGo.transform.SetParent(lcRt, false);
            _latestTickBadgeRt = badgeGo.GetComponent<RectTransform>();
            _latestTickBadgeRt.anchorMin = new Vector2(0.5f, 0.5f);
            _latestTickBadgeRt.anchorMax = new Vector2(0.5f, 0.5f);
            _latestTickBadgeRt.pivot = new Vector2(0.5f, 0f);
            _latestTickBadgeRt.sizeDelta = new Vector2(84f, 18f);
            var badgeImg = badgeGo.GetComponent<Image>();
            badgeImg.color = AriaHudTheme.HeaderBgSolid;
            badgeImg.raycastTarget = false;
            badgeGo.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorder;

            _latestTickBadgeText = CreateText(badgeGo.transform, "Value", 10f, FontStyles.Bold, TextAlignmentOptions.Center, AriaHudTheme.GoldPrimary);
            _latestTickBadgeText.raycastTarget = false;

            // Place range buttons LAST in hierarchy so they sit above all chart graphics & text
            string[] ranges = { "1D", "1W", "1M", "3M", "1Y" };
            for (int i = 0; i < ranges.Length; i++)
            {
                string rk = ranges[i];
                float xOffset = -10f - ((ranges.Length - 1 - i) * 38f);
                var rBtn = panelsBuilder.CreateButton(chartBox, $"Range_{rk}", rk,
                    new Vector2(1f, 1f), new Vector2(xOffset, -6f), new Vector2(34f, 20f));
                rBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 1f);
                rBtn.GetComponentInChildren<TextMeshProUGUI>().fontSize = 9.5f;
                rBtn.transform.SetAsLastSibling();
                rBtn.onClick.AddListener(() => SelectTimeRange(rk));
                _rangeButtons[rk] = rBtn;
            }

            _latestTickBadgeText = CreateText(badgeGo.transform, "Value", 10f, FontStyles.Bold, TextAlignmentOptions.Center, AriaHudTheme.GoldPrimary);

            var rightPane = CreateBox(root, "RightExecutionPane", AriaHudTheme.PanelBg,
                new Vector2(0.62f, 0f), new Vector2(1f, 1f), new Vector2(6f, 0f), Vector2.zero);

            var ticketBox = CreateBox(rightPane, "OrderTicket", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(10f, -210f), new Vector2(-10f, -10f));

            var sideBtn = panelsBuilder.CreateButton(ticketBox, "SideToggleBtn", "SIDE: BUY",
                new Vector2(0.5f, 1f), new Vector2(0f, -12f), new Vector2(330f, 30f));
            sideBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            _sideToggleLabel = sideBtn.GetComponentInChildren<TextMeshProUGUI>();
            sideBtn.onClick.AddListener(ToggleOrderSide);

            _qtyInput = CreateInputField(ticketBox, "QtyInput", "1",
                new Vector2(0.5f, 1f), new Vector2(0f, -52f), new Vector2(330f, 32f),
                TMP_InputField.ContentType.DecimalNumber, "QTY");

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
            _mcpLogText.text = "<color=#F5B841>[MCP // INIT]</color> Connecting to Robinhood Paper Sandbox...\n";
        }

        // --- Tab 1: Analytics // P&L ---
        private void BuildAnalyticsTab(RectTransform root)
        {
            var kpiBox = CreateBox(root, "AnalyticsKpiBox", AriaHudTheme.PanelBg,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(0f, -96f), Vector2.zero);
            _analyticsKpiText = CreateText(kpiBox, "KpiText", 12f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.TextWarm);
            _analyticsKpiText.rectTransform.offsetMin = new Vector2(14f, 8f);
            _analyticsKpiText.rectTransform.offsetMax = new Vector2(-14f, -8f);
            _analyticsKpiText.richText = true;
            _analyticsKpiText.text = "Loading P&L analytics...";

            var detailBox = CreateBox(root, "AnalyticsDetailBox", AriaHudTheme.HeaderBgSolid,
                new Vector2(0f, 0f), new Vector2(1f, 1f), Vector2.zero, new Vector2(0f, -104f));
            panelsBuilder.CreateScrollArea(detailBox, new Vector2(10f, 10f), new Vector2(-10f, -10f), out RectTransform content);
            _analyticsBreakdownText = CreateText(content, "BreakdownText", 11.5f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
            _analyticsBreakdownText.richText = true;
            _analyticsBreakdownText.textWrappingMode = TextWrappingModes.Normal;
        }

        // --- Tab 2: Indicators // Scanner ---
        private void BuildScannerTab(RectTransform root)
        {
            var panel = CreateBox(root, "ScannerPanel", AriaHudTheme.PanelBg, Vector2.zero, Vector2.one, Vector2.zero, Vector2.zero);
            var header = CreateText(panel, "ScannerHeader", 10.5f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            header.rectTransform.anchorMin = new Vector2(0f, 1f);
            header.rectTransform.anchorMax = new Vector2(1f, 1f);
            header.rectTransform.offsetMin = new Vector2(14f, -34f);
            header.rectTransform.offsetMax = new Vector2(-14f, -8f);
            header.text = "SYMBOL      LAST PX      1D CHG%     RSI(14)     SMA(20)     SMA(50)     REL VOL     SIGNAL";

            panelsBuilder.CreateScrollArea(panel, new Vector2(10f, 10f), new Vector2(-10f, -38f), out RectTransform content);
            _scannerTableText = CreateText(content, "ScannerTable", 11.5f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
            _scannerTableText.richText = true;
            _scannerTableText.textWrappingMode = TextWrappingModes.Normal;
            _scannerTableText.text = "Running Postgres bar technical scan...";
        }

        // --- Tab 3: Order Ledger (Agentic Attribution) ---
        private void BuildOrderLedgerTab(RectTransform root)
        {
            var panel = CreateBox(root, "LedgerPanel", AriaHudTheme.PanelBg, Vector2.zero, Vector2.one, Vector2.zero, Vector2.zero);

            string[] filters = { "ALL", "MAIN_AGENT", "SUBAGENT", "MANUAL_HUD" };
            for (int i = 0; i < filters.Length; i++)
            {
                string fKey = filters[i] == "ALL" ? "" : filters[i];
                var btn = panelsBuilder.CreateButton(panel, $"Filter_{filters[i]}", $"[{filters[i]}]",
                    new Vector2(0f, 1f), new Vector2(12f + (i * 138f), -8f), new Vector2(130f, 22f));
                btn.GetComponent<RectTransform>().pivot = new Vector2(0f, 1f);
                btn.GetComponentInChildren<TextMeshProUGUI>().fontSize = 9.5f;
                btn.onClick.AddListener(() =>
                {
                    _ledgerExecutorFilter = fKey;
                    StartCoroutine(FetchFullLedger(_ledgerExecutorFilter));
                });
            }

            var header = CreateText(panel, "LedgerHeader", 10f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            header.rectTransform.anchorMin = new Vector2(0f, 1f);
            header.rectTransform.anchorMax = new Vector2(1f, 1f);
            header.rectTransform.offsetMin = new Vector2(14f, -56f);
            header.rectTransform.offsetMax = new Vector2(-14f, -34f);
            header.text = "TIME (UTC)        EXECUTOR / AGENT         PROCESS // TASK              SIDE   SYMBOL     QTY      FILL PX      REALIZED P&L";

            panelsBuilder.CreateScrollArea(panel, new Vector2(10f, 10f), new Vector2(-10f, -60f), out RectTransform content);
            _ledgerTableText = CreateText(content, "LedgerTable", 11f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
            _ledgerTableText.richText = true;
            _ledgerTableText.textWrappingMode = TextWrappingModes.Normal;
            _ledgerTableText.text = "Loading agentic order ledger...";
        }

        // --- Coroutines for Analytics, Scanner & Ledger ---
        private IEnumerator FetchAnalytics()
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/analytics";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success && _analyticsKpiText != null)
                {
                    string json = req.downloadHandler.text;
                    float realPnl = ExtractFloatField(json, 0, "realized_pnl");
                    float unrealPnl = ExtractFloatField(json, 0, "unrealized_pnl");
                    float netPnl = ExtractFloatField(json, 0, "net_pnl");
                    float winRate = ExtractFloatField(json, 0, "win_rate_pct");
                    float pf = ExtractFloatField(json, 0, "profit_factor");
                    float totalOrders = ExtractFloatField(json, 0, "total_orders");
                    float closedTrades = ExtractFloatField(json, 0, "closed_trades");

                    string rCol = realPnl >= 0 ? "#5CE08A" : "#E06055";
                    string uCol = unrealPnl >= 0 ? "#5CE08A" : "#E06055";
                    string nCol = netPnl >= 0 ? "#5CE08A" : "#E06055";

                    _analyticsKpiText.text =
                        $"REALIZED P&L: <color={rCol}>{realPnl:+$#,##0.00;-$#,##0.00;$0.00}</color>    |    " +
                        $"UNREALIZED P&L: <color={uCol}>{unrealPnl:+$#,##0.00;-$#,##0.00;$0.00}</color>    |    " +
                        $"NET P&L: <color={nCol}>{netPnl:+$#,##0.00;-$#,##0.00;$0.00}</color>\n" +
                        $"WIN RATE: {winRate:0.0}% ({closedTrades:0} closed / {totalOrders:0} total orders)    |    PROFIT FACTOR: {pf:0.00}";

                    var sb = new StringBuilder();
                    sb.AppendLine("<color=#F5B841><b>ATTRIBUTION BY AGENT / EXECUTOR</b></color>");
                    int agIdx = json.IndexOf("\"by_agent\":", StringComparison.Ordinal);
                    if (agIdx >= 0)
                    {
                        int c = agIdx;
                        while ((c = json.IndexOf("\"agent\":", c, StringComparison.Ordinal)) >= 0)
                        {
                            string ag = ExtractStringField(json, c, "agent");
                            float trades = ExtractFloatField(json, c, "closed_trades");
                            float pnl = ExtractFloatField(json, c, "realized_pnl");
                            string pCol = pnl >= 0 ? "#5CE08A" : "#E06055";
                            sb.AppendLine($"  • {ag,-22} Closed: {trades,3:0}   Realized P&L: <color={pCol}>{pnl:+$#,##0.00;-$#,##0.00;$0.00}</color>");
                            c += 10;
                        }
                    }

                    sb.AppendLine("\n<color=#F5B841><b>REALIZED P&L BY TICKER</b></color>");
                    int symIdx = json.IndexOf("\"by_symbol\":", StringComparison.Ordinal);
                    int endSym = agIdx > symIdx ? agIdx : json.Length;
                    if (symIdx >= 0)
                    {
                        int c = symIdx;
                        while (c < endSym && (c = json.IndexOf("\"symbol\":", c, StringComparison.Ordinal)) >= 0 && c < endSym)
                        {
                            string sym = ExtractStringField(json, c, "symbol");
                            float trades = ExtractFloatField(json, c, "trades");
                            float pnl = ExtractFloatField(json, c, "realized_pnl");
                            string pCol = pnl >= 0 ? "#5CE08A" : "#E06055";
                            sb.AppendLine($"  • {sym,-12} Closed: {trades,3:0}   Realized P&L: <color={pCol}>{pnl:+$#,##0.00;-$#,##0.00;$0.00}</color>");
                            c += 10;
                        }
                    }
                    _analyticsBreakdownText.text = sb.ToString();
                }
            }
        }

        private IEnumerator FetchScanner()
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/scanner";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success && _scannerTableText != null)
                {
                    string json = req.downloadHandler.text;
                    var sb = new StringBuilder();
                    int c = 0;
                    while ((c = json.IndexOf("\"symbol\":", c, StringComparison.Ordinal)) >= 0)
                    {
                        string sym = ExtractStringField(json, c, "symbol");
                        float px = ExtractFloatField(json, c, "last_price");
                        float chg = ExtractFloatField(json, c, "chg_pct");
                        float rsi = ExtractFloatField(json, c, "rsi_14");
                        float sma20 = ExtractFloatField(json, c, "sma_20");
                        float sma50 = ExtractFloatField(json, c, "sma_50");
                        float rvol = ExtractFloatField(json, c, "rel_vol");
                        string sig = ExtractStringField(json, c, "signal");

                        string chgCol = chg >= 0 ? "#5CE08A" : "#E06055";
                        string sigCol = sig.Contains("BULL") || sig == "OVERSOLD" ? "#5CE08A"
                            : (sig.Contains("BEAR") || sig == "OVERBOUGHT" ? "#E06055" : "#C9963B");

                        sb.AppendLine(
                            $"{sym,-10} ${px,8:N2}   <color={chgCol}>{chg,+6:0.00}%</color>    {rsi,6:0.0}    ${sma20,8:N2}   ${sma50,8:N2}     {rvol,5:0.00}x    <color={sigCol}>{sig}</color>");
                        c += 10;
                    }
                    _scannerTableText.text = sb.Length > 0
                        ? sb.ToString()
                        : "No stored daily bars yet. Wait for startup historical sync to finish.";
                }
            }
        }

        private IEnumerator FetchFullLedger(string executorFilter)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/orders?limit=60";
            if (!string.IsNullOrEmpty(executorFilter))
                url += $"&executor_type={UnityWebRequest.EscapeURL(executorFilter)}";

            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success && _ledgerTableText != null)
                {
                    string json = req.downloadHandler.text;
                    var sb = new StringBuilder();
                    int c = 0;
                    while ((c = json.IndexOf("\"order_id\":", c, StringComparison.Ordinal)) >= 0)
                    {
                        string ts = ExtractStringField(json, c, "created_at");
                        if (ts.Length >= 16) ts = ts.Substring(5, 11).Replace("T", " ");
                        string execType = ExtractStringField(json, c, "executor_type");
                        string subRole = ExtractStringField(json, c, "subagent_role");
                        string proc = ExtractStringField(json, c, "process_name");
                        string taskDesc = ExtractStringField(json, c, "task_description");
                        string sym = ExtractStringField(json, c, "symbol");
                        string side = ExtractStringField(json, c, "side");
                        float qty = ExtractFloatField(json, c, "qty");
                        float px = ExtractFloatField(json, c, "fill_price");
                        float pnl = ExtractFloatField(json, c, "realized_pnl");
                        string rationale = ExtractStringField(json, c, "rationale");

                        string actor = !string.IsNullOrEmpty(subRole) ? $"SUB:{subRole.ToUpper()}" : execType;
                        string taskLabel = !string.IsNullOrEmpty(taskDesc) ? taskDesc : proc;
                        if (taskLabel.Length > 24) taskLabel = taskLabel.Substring(0, 21) + "...";
                        string sideCol = side == "BUY" ? "#5CE08A" : "#E06055";
                        string pnlStr = side == "SELL"
                        ? $"<color={(pnl >= 0 ? "#5CE08A" : "#E06055")}>{pnl:+$#,##0.00;-$#,##0.00;$0.00}"
                        : "--";
                        sb.AppendLine($"{ts,-15} {actor,-22} {taskLabel,-26} <color={sideCol}>{side,-5} {sym,-9} {qty,6:0.##}   ${px,8:N2}    {pnlStr}");
                        if (!string.IsNullOrEmpty(rationale))
                            sb.AppendLine($"   <color=#C9963B>Thesis: {rationale}");
                        c += 12;
                    }
                    _ledgerTableText.text = sb.Length > 0 ? sb.ToString() : "No orders recorded yet.";
                }
            }
        }     

// --- Backend Sync, Watchlists & Historicals ---

        private IEnumerator InitialLoadAndPollRoutine()
        {
            yield return FetchAllWatchlists();
            yield return FetchAccountAndQuotes();
            yield return FetchOrderHistory();
            yield return FetchHistoricals(_selectedSymbol, _selectedRange);

            while (true)
            {
                yield return new WaitForSecondsRealtime(pollIntervalSeconds);
                bool windowOpen = panelsBuilder != null && panelsBuilder.TradingWindowBody != null &&
                                  panelsBuilder.TradingWindowBody.gameObject.activeInHierarchy;
                if (windowOpen && !_isSyncing)
                {
                    yield return FetchAccountAndQuotes();
                }
            }
        }

        private IEnumerator FetchAllWatchlists()
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/watchlists";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    ParseWatchlistsJson(req.downloadHandler.text);
                }
            }
        }

        private void ParseWatchlistsJson(string json)
        {
            int idx = json.IndexOf("\"watchlists\":", StringComparison.Ordinal);
            if (idx < 0) return;

            var parsedLists = new List<RhWatchlistInfo>();
            int cursor = idx + 13;
            while ((cursor = json.IndexOf("\"list_id\":", cursor, StringComparison.Ordinal)) >= 0)
            {
                string lid = ExtractStringField(json, cursor, "list_id");
                string dname = ExtractStringField(json, cursor, "display_name");
                string otype = ExtractStringField(json, cursor, "owner_type");

                int nextList = json.IndexOf("\"list_id\":", cursor + 10, StringComparison.Ordinal);
                int blockEnd = nextList >= 0 ? nextList : json.Length;

                var syms = new List<string>();
                int symsIdx = json.IndexOf("\"symbols\":", cursor, StringComparison.Ordinal);
                if (symsIdx >= 0 && symsIdx < blockEnd)
                {
                    int arrStart = json.IndexOf('[', symsIdx);
                    int arrEnd = json.IndexOf(']', arrStart);
                    if (arrStart >= 0 && arrEnd > arrStart)
                    {
                        string inner = json.Substring(arrStart + 1, arrEnd - arrStart - 1);
                        string[] parts = inner.Split(',');
                        foreach (string rawPart in parts)
                        {
                            string s = rawPart.Trim().Trim('"').Trim();
                            if (!string.IsNullOrEmpty(s)) syms.Add(s);
                        }
                    }
                }

                if (!string.IsNullOrEmpty(lid))
                {
                    parsedLists.Add(new RhWatchlistInfo
                    {
                        list_id = lid,
                        display_name = string.IsNullOrEmpty(dname) ? lid : dname,
                        owner_type = string.IsNullOrEmpty(otype) ? "custom" : otype,
                        symbols = syms
                    });
                }
                cursor += 12;
            }

            if (parsedLists.Count > 0)
            {
                _watchlists.Clear();
                _watchlists.AddRange(parsedLists);

                if (_watchlistDropdown != null)
                {
                    var opts = new List<TMP_Dropdown.OptionData>();
                    foreach (var wl in _watchlists)
                    {
                        string suffix = wl.owner_type == "robinhood" ? " [RO]" : "";
                        opts.Add(new TMP_Dropdown.OptionData($"{wl.display_name}{suffix}"));
                    }
                    _watchlistDropdown.options = opts;
                    _activeWatchlistIndex = Mathf.Clamp(_activeWatchlistIndex, 0, _watchlists.Count - 1);
                    _watchlistDropdown.SetValueWithoutNotify(_activeWatchlistIndex);
                    ApplyWatchlistPermissions(_watchlists[_activeWatchlistIndex]);
                }
            }
        }

        private void OnWatchlistSelected(int index)
        {
            if (index < 0 || index >= _watchlists.Count) return;
            _activeWatchlistIndex = index;
            var wl = _watchlists[index];
            ApplyWatchlistPermissions(wl);

            if (wl.symbols.Count == 0 && wl.list_id != "local_postgres")
            {
                StartCoroutine(FetchWatchlistItemsAndActivate(wl));
            }
            else
            {
                ActivateWatchlistSymbols(wl);
            }
        }

        private IEnumerator FetchWatchlistItemsAndActivate(RhWatchlistInfo wl)
        {
            AppendLog($"<color=#F5B841>[WATCHLIST]</color> Loading items for {wl.display_name}...");
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/watchlists/{UnityWebRequest.EscapeURL(wl.list_id)}/items";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    string json = req.downloadHandler.text;
                    int arrStart = json.IndexOf('[');
                    int arrEnd = json.IndexOf(']', Mathf.Max(0, arrStart));
                    if (arrStart >= 0 && arrEnd > arrStart)
                    {
                        wl.symbols.Clear();
                        string inner = json.Substring(arrStart + 1, arrEnd - arrStart - 1);
                        foreach (string rawPart in inner.Split(','))
                        {
                            string s = rawPart.Trim().Trim('"').Trim();
                            if (!string.IsNullOrEmpty(s)) wl.symbols.Add(s);
                        }
                    }
                }
            }
            ActivateWatchlistSymbols(wl);
        }

        private void ActivateWatchlistSymbols(RhWatchlistInfo wl)
        {
            var toDestroy = new List<string>();
            foreach (var kv in _rowLabels)
            {
                var asset = _assets.Find(a => a.symbol == kv.Key);
                if (asset == null || asset.shares <= 0f)
                {
                    if (kv.Value != null) Destroy(kv.Value.transform.parent.gameObject);
                    toDestroy.Add(kv.Key);
                }
            }
            foreach (string s in toDestroy)
            {
                _rowLabels.Remove(s);
                _assets.RemoveAll(a => a.symbol == s && a.shares <= 0f);
            }

            // Cap live quote batch at top 25 symbols per list to keep refresh snappy
            int limit = Mathf.Min(wl.symbols.Count, 25);
            for (int i = 0; i < limit; i++)
            {
                string sym = wl.symbols[i];
                AddAsset(sym, 100f);
                EnsureAssetRow(sym);
            }

            if (limit > 0 && !wl.symbols.GetRange(0, limit).Contains(_selectedSymbol))
            {
                _selectedSymbol = wl.symbols[0];
                StartCoroutine(FetchHistoricals(_selectedSymbol, _selectedRange));
            }

            AppendLog($"<color=#F5B841>[WATCHLIST]</color> Active: {wl.display_name} ({limit}/{wl.symbols.Count} shown).");
            StartCoroutine(FetchAccountAndQuotes());
        }

        private void ApplyWatchlistPermissions(RhWatchlistInfo wl)
        {
            bool writable = wl.owner_type == "custom";
            if (_tickerInput != null) _tickerInput.interactable = writable;
            if (_addTickerBtn != null) _addTickerBtn.interactable = writable;
            if (_remTickerBtn != null) _remTickerBtn.interactable = writable;
        }

        private void SubmitWatchlistAction(string action)
        {
            if (_tickerInput == null) return;
            string sym = _tickerInput.text.Trim().ToUpper();
            if (string.IsNullOrEmpty(sym)) return;
            _tickerInput.text = "";

            string activeListId = (_activeWatchlistIndex >= 0 && _activeWatchlistIndex < _watchlists.Count)
                ? _watchlists[_activeWatchlistIndex].list_id
                : "local_postgres";

            StartCoroutine(PostWatchlistUpdate(activeListId, action, sym));
        }

        private IEnumerator PostWatchlistUpdate(string listId, string action, string symbol)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/watchlist";
            var payload = new WatchlistRequestPayload { list_id = listId, action = action, symbol = symbol };
            string bodyJson = JsonUtility.ToJson(payload);

            using (UnityWebRequest req = new UnityWebRequest(url, "POST"))
            {
                req.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(bodyJson));
                req.downloadHandler = new DownloadHandlerBuffer();
                req.SetRequestHeader("Content-Type", "application/json");
                yield return req.SendWebRequest();

                if (req.result == UnityWebRequest.Result.Success)
                {
                    if (_activeWatchlistIndex >= 0 && _activeWatchlistIndex < _watchlists.Count)
                    {
                        var wl = _watchlists[_activeWatchlistIndex];
                        if (action == "add" && !wl.symbols.Contains(symbol)) wl.symbols.Add(symbol);
                        if (action == "remove") wl.symbols.Remove(symbol);
                    }

                    if (action == "remove") RemoveAssetRow(symbol);
                    string verb = action == "add" ? "Added" : "Removed";
                    AppendLog($"<color=#F5B841>[WATCHLIST]</color> {verb} {symbol}.");
                    yield return FetchAccountAndQuotes();
                }
                else
                {
                    AppendLog($"<color=#E06055>[WATCHLIST ERROR]</color> {req.error}");
                }
            }
        }

        private void RemoveAssetRow(string sym)
        {
            if (_rowLabels.TryGetValue(sym, out var lbl) && lbl != null)
            {
                Destroy(lbl.transform.parent.gameObject);
                _rowLabels.Remove(sym);
            }
            _assets.RemoveAll(a => a.symbol == sym && a.shares <= 0f);
            if (_selectedSymbol == sym && _assets.Count > 0)
            {
                _selectedSymbol = _assets[0].symbol;
                StartCoroutine(FetchHistoricals(_selectedSymbol, _selectedRange));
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

            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/account";
            if (_activeWatchlistIndex > 0 && _activeWatchlistIndex < _watchlists.Count)
            {
                var syms = _watchlists[_activeWatchlistIndex].symbols;
                string joined = string.Join(",", syms);
                url += $"?symbols={UnityWebRequest.EscapeURL(joined)}";
            }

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

        private void SelectTimeRange(string rk)
        {
            if (_selectedRange == rk) return;
            _selectedRange = rk;
            UpdateRangeButtonHighlight();
            StartCoroutine(FetchHistoricals(_selectedSymbol, _selectedRange));
        }

        private void UpdateRangeButtonHighlight()
        {
            foreach (var kv in _rangeButtons)
            {
                if (kv.Value == null) continue;
                bool active = kv.Key == _selectedRange;
                kv.Value.GetComponent<Image>().color = active
                    ? AriaHudTheme.GoldBorderDim
                    : AriaHudTheme.HeaderBg;
            }
        }

        private IEnumerator FetchHistoricals(string symbol, string rangeKey)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/trading/historicals?symbol={UnityWebRequest.EscapeURL(symbol)}&range={rangeKey}";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    string json = req.downloadHandler.text;
                    var pts = new List<float>();
                    int cursor = 0;
                    while ((cursor = json.IndexOf("\"p\":", cursor, StringComparison.Ordinal)) >= 0)
                    {
                        float val = ExtractFloatField(json, cursor - 1, "p");
                        if (val > 0f) pts.Add(val);
                        cursor += 4;
                    }
                    var asset = _assets.Find(a => a.symbol == symbol);
                    if (asset != null && pts.Count > 0)
                    {
                        asset.history.Clear();
                        asset.history.AddRange(pts);
                        RefreshLineChart(asset);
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
            float equityBuyingPower = ExtractFloatField(json, 0, "equity_buying_power");
            float cryptoBuyingPower = ExtractFloatField(json, 0, "crypto_buying_power");

            if (cash >= 0f) _cash = cash;
            if (equity > 0f) _totalEquity = equity;
            if (equityBuyingPower >= 0f) _eqCash = equityBuyingPower;
            if (cryptoBuyingPower >= 0f) _crCash = cryptoBuyingPower;
            _unrealizedPnl = unrealized;

            foreach (var a in _assets)
            {
                a.shares = 0f;
                a.avgCost = 0f;
            }

            int quotesIdx = json.IndexOf("\"quotes\":", StringComparison.Ordinal);
            int posIdx = json.IndexOf("\"positions\":", StringComparison.Ordinal);

            if (quotesIdx >= 0)
            {
                int qEnd = (posIdx > quotesIdx) ? posIdx : json.Length;
                int qCursor = quotesIdx + 9;

                while (qCursor < qEnd && (qCursor = json.IndexOf("\"symbol\":", qCursor, StringComparison.Ordinal)) >= 0 && qCursor < qEnd)
                {
                    string sym = ExtractStringField(json, qCursor, "symbol");
                    float px = ExtractFloatField(json, qCursor, "price");
                    if (!string.IsNullOrEmpty(sym))
                    {
                        var asset = _assets.Find(x => x.symbol == sym);
                        if (asset == null)
                        {
                            AddAsset(sym, px > 0f ? px : 100f);
                            asset = _assets[_assets.Count - 1];
                            EnsureAssetRow(sym);
                        }
                        if (px > 0f)
                        {
                            asset.price = px;
                            if (_selectedRange == "1D" && (asset.history.Count == 0 || !Mathf.Approximately(asset.history[asset.history.Count - 1], px)))
                            {
                                asset.history.Add(px);
                                if (asset.history.Count > 80) asset.history.RemoveAt(0);
                            }
                        }
                    }
                    qCursor += 12;
                }
            }

            if (posIdx >= 0)
            {
                int endPosIdx = quotesIdx > posIdx ? quotesIdx : json.Length;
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
                        EnsureAssetRow(sym);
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

        private void EnsureAssetRow(string sym)
        {
            if (_watchlistContent == null || _rowLabels.ContainsKey(sym)) return;

            var rowBtn = panelsBuilder.CreateButton(_watchlistContent, $"Row_{sym}", "", Vector2.zero, Vector2.zero, new Vector2(0f, 34f));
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
            StartCoroutine(FetchHistoricals(_selectedSymbol, _selectedRange));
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
            _telemetryBanner.text = $"EQUITY: ${_totalEquity:N2}  |  RHS BP: ${_eqCash:N2}  |  RHC CRYPTO: ${_crCash:N2}  |  UNREALIZED: <color={pnlColor}>{_unrealizedPnl:+$#,##0.00;-$#,##0.00;$0.00}</color>";

            var selected = _assets.Find(a => a.symbol == _selectedSymbol);
            if (selected != null)
            {
                RefreshLineChart(selected);
            }
        }

        private void RefreshLineChart(SimAsset selected)
        {
            if (_lineChart == null || selected == null) return;
            _selectedSymbolTitle.text = $"{selected.symbol} // ${selected.price:N2} ({_selectedRange})";

            _lineChart.SetSeries(selected.history);
            Canvas.ForceUpdateCanvases();

            if (_latestTickBadgeRt != null && _latestTickBadgeText != null)
            {
                _latestTickBadgeText.text = $"${selected.price:N2}";
                Rect chartRect = _lineChart.rectTransform.rect;
                Vector2 pos = _lineChart.LatestPointLocalPos + new Vector2(0f, 8f);
                float halfW = _latestTickBadgeRt.sizeDelta.x * 0.5f;
                pos.x = Mathf.Clamp(pos.x, chartRect.xMin + halfW + 4f, chartRect.xMax - halfW - 4f);
                pos.y = Mathf.Min(pos.y, chartRect.yMax - _latestTickBadgeRt.sizeDelta.y - 2f);
                _latestTickBadgeRt.anchoredPosition = pos;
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

        private TMP_Dropdown CreateDropdown(Transform parent, string name, Vector2 anchor, Vector2 pos, Vector2 size)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(TMP_Dropdown), typeof(Outline));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = new Vector2(0f, 1f);
            rt.anchoredPosition = pos;
            rt.sizeDelta = size;
            go.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            go.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorder;

            var cap = CreateText(go.transform, "Caption", 10.5f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            cap.rectTransform.offsetMin = new Vector2(8f, 0f);
            cap.rectTransform.offsetMax = new Vector2(-22f, 0f);

            var arrow = CreateText(go.transform, "Arrow", 10f, FontStyles.Bold, TextAlignmentOptions.Center, AriaHudTheme.GoldSecondary);
            arrow.rectTransform.anchorMin = new Vector2(1f, 0f);
            arrow.rectTransform.anchorMax = new Vector2(1f, 1f);
            arrow.rectTransform.offsetMin = new Vector2(-20f, 0f);
            arrow.rectTransform.offsetMax = Vector2.zero;
            arrow.text = "v";

            var templateGo = new GameObject("Template", typeof(RectTransform), typeof(Image), typeof(ScrollRect), typeof(Outline));
            templateGo.transform.SetParent(go.transform, false);
            var tRt = templateGo.GetComponent<RectTransform>();
            tRt.anchorMin = new Vector2(0f, 0f);
            tRt.anchorMax = new Vector2(1f, 0f);
            tRt.pivot = new Vector2(0.5f, 1f);
            tRt.anchoredPosition = Vector2.zero;
            tRt.sizeDelta = new Vector2(0f, 160f);
            templateGo.GetComponent<Image>().color = AriaHudTheme.PanelBgSolid;
            templateGo.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorderBright;

            var viewportGo = new GameObject("Viewport", typeof(RectTransform), typeof(RectMask2D));
            viewportGo.transform.SetParent(templateGo.transform, false);
            var vpRt = viewportGo.GetComponent<RectTransform>();
            vpRt.anchorMin = Vector2.zero;
            vpRt.anchorMax = Vector2.one;
            vpRt.offsetMin = Vector2.zero;
            vpRt.offsetMax = Vector2.zero;

            var contentGo = new GameObject("Content", typeof(RectTransform));
            contentGo.transform.SetParent(viewportGo.transform, false);
            var cRt = contentGo.GetComponent<RectTransform>();
            cRt.anchorMin = new Vector2(0f, 1f);
            cRt.anchorMax = new Vector2(1f, 1f);
            cRt.pivot = new Vector2(0.5f, 1f);
            cRt.sizeDelta = new Vector2(0f, 24f);

            var itemGo = new GameObject("Item", typeof(RectTransform), typeof(Toggle), typeof(Image));
            itemGo.transform.SetParent(contentGo.transform, false);
            var iRt = itemGo.GetComponent<RectTransform>();
            iRt.anchorMin = new Vector2(0f, 0.5f);
            iRt.anchorMax = new Vector2(1f, 0.5f);
            iRt.sizeDelta = new Vector2(0f, 24f);
            itemGo.GetComponent<Image>().color = AriaHudTheme.HeaderBg;

            var itemLbl = CreateText(itemGo.transform, "Item Label", 10.5f, FontStyles.Normal, TextAlignmentOptions.MidlineLeft, AriaHudTheme.TextWarm);
            itemLbl.rectTransform.offsetMin = new Vector2(8f, 0f);
            itemLbl.rectTransform.offsetMax = new Vector2(-8f, 0f);

            var toggle = itemGo.GetComponent<Toggle>();
            toggle.targetGraphic = itemGo.GetComponent<Image>();

            var sr = templateGo.GetComponent<ScrollRect>();
            sr.viewport = vpRt;
            sr.content = cRt;
            sr.horizontal = false;

            templateGo.SetActive(false);

            var dd = go.GetComponent<TMP_Dropdown>();
            dd.captionText = cap;
            dd.template = tRt;
            dd.itemText = itemLbl;
            return dd;
        }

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

        private TMP_InputField CreateInputField(Transform parent, string name, string defaultVal, Vector2 anchor, Vector2 pos, Vector2 size, TMP_InputField.ContentType contentType = TMP_InputField.ContentType.DecimalNumber, string placeholderText = "")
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
            taRt.offsetMin = new Vector2(8f, 2f);
            taRt.offsetMax = new Vector2(-8f, -2f);

            if (!string.IsNullOrEmpty(placeholderText))
            {
                var ph = CreateText(textArea.transform, "Placeholder", 10.5f, FontStyles.Italic, TextAlignmentOptions.Center, AriaHudTheme.TextWarmMuted);
                ph.text = placeholderText;
                go.GetComponent<TMP_InputField>().placeholder = ph;
            }

            var txt = CreateText(textArea.transform, "Text", 11.5f, FontStyles.Bold, TextAlignmentOptions.Center, AriaHudTheme.GoldPrimary);
            var input = go.GetComponent<TMP_InputField>();
            input.textViewport = taRt;
            input.textComponent = txt;
            input.contentType = contentType;
            input.text = defaultVal;
            return input;
        }
    }
}


