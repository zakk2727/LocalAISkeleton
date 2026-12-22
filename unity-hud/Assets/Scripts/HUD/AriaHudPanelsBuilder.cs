using System;
using System.Collections;
using System.Collections.Generic;
using TMPro;
using UnityEngine;
using UnityEngine.UI;

namespace ARIA.HUD
{
    [RequireComponent(typeof(AriaHudFeatureManager))]
    public class AriaHudPanelsBuilder : MonoBehaviour
    {
        [Header("3D Room Configuration")]
        [SerializeField] private Transform roomCenter;
        [SerializeField] private Camera mainCamera;
        [SerializeField] private float roomRadius = 16f;
        [SerializeField] private float canvasWorldScale = 0.029f;

        public RectTransform FrontStationRoot { get; private set; }
        public RectTransform RightDashboardsRoot { get; private set; }
        public RectTransform RearReserveRoot { get; private set; }
        public RectTransform LeftAdminRoot { get; private set; }
        public RectTransform TradingWindowBody { get; private set; }

        private AriaHudFeatureManager _mgr;
        private int _leftDockCount;

        public bool IsLeftAdminBuilt { get; private set; }
        public event Action OnLeftAdminBuilt;

        /*
        private void Awake()
        {
            _mgr = GetComponent<AriaHudFeatureManager>();
            if (mainCamera == null) mainCamera = Camera.main;

            if (roomCenter == null)
            {
                var found = GameObject.Find("WorldHudRoom");
                if (found != null) roomCenter = found.transform;
            }

            // 1. Spawn the 4 curved/angled 3D walls around AriaCore
            FrontStationRoot = CreateStationCanvas("Station_01_FrontCore", 0f);
            RightDashboardsRoot = CreateStationCanvas("Station_02_RightDashboards", 90f);
            RearReserveRoot = CreateStationCanvas("Station_03_RearReserve", 180f);
            LeftAdminRoot = CreateStationCanvas("Station_04_LeftAdmin", -90f);

            // 2. Keep persistent controls on the Screen-Space Overlay (this.transform)
            BuildTopControls(transform);

            // 3. Build existing drawers onto the Front 3D Wall (FrontStationRoot)
            BuildSessionsDrawer(FrontStationRoot);
            BuildTranscriptDrawer(FrontStationRoot);
            BuildSubAgentTraceDrawer(FrontStationRoot);
            BuildRightDrawerColumn(FrontStationRoot);

            // 4. Add placeholder headers on Right & Left walls so you can verify swiping immediately
            BuildStationPlaceholder(RightDashboardsRoot, "SECTOR 02 // STACK & GPU TELEMETRY");
            //BuildStationPlaceholder(LeftAdminRoot, "SECTOR 04 // SYSTEM ADMIN CONSOLE");
            BuildStationPlaceholder(RearReserveRoot, "SECTOR 03 // AUXILIARY BAY");

            // Dockable window shell on Sector 04 (LeftAdminRoot) ready for Robinhood Agent MCP
            var tradingWin = CreateDockableWindowOnParent(LeftAdminRoot, "RobinhoodSimWindow", "ROBINHOOD // AGENT MCP SIM", new Vector2(1080f, 660f), out RectTransform tradingBody);
            TradingWindowBody = tradingBody;
            _mgr.allDockableWindows.Add(tradingWin);
        }

        */

        private void Awake()
        {
            _mgr = GetComponent<AriaHudFeatureManager>();
            if (mainCamera == null) mainCamera = Camera.main;

            if (roomCenter == null)
            {
                var found = GameObject.Find("WorldHudRoom");
                if (found != null) roomCenter = found.transform;
            }

            // Build ONLY Sector 01 (Front Station) + persistent top controls on Frame 0
            BuildFrontStation();
        }

        private void Start()
        {
            StartCoroutine(BuildSecondarySectorsRoutine());
        }

        private IEnumerator BuildSecondarySectorsRoutine()
        {
            // Yield 1 frame so FrontStation renders and WebSocket connects first
            yield return null;
            BuildRightDashboards();

            yield return null;
            BuildRearReserve();

            yield return null;
            BuildLeftAdmin();
            IsLeftAdminBuilt = true;
            OnLeftAdminBuilt?.Invoke();
        }

        private void BuildFrontStation()
        {
            FrontStationRoot = CreateStationCanvas("Station_01_FrontCore", 0f);

            // Keep persistent controls on the Screen-Space Overlay (this.transform)
            BuildTopControls(transform);

            // Build drawers onto the Front 3D Wall (FrontStationRoot)
            BuildSessionsDrawer(FrontStationRoot);
            BuildTranscriptDrawer(FrontStationRoot);
            BuildSubAgentTraceDrawer(FrontStationRoot);
            BuildRightDrawerColumn(FrontStationRoot);
        }

        private void BuildRightDashboards()
        {
            RightDashboardsRoot = CreateStationCanvas("Station_02_RightDashboards", 90f);
            BuildStationPlaceholder(RightDashboardsRoot, "SECTOR 02 // STACK & GPU TELEMETRY");
        }

        private void BuildRearReserve()
        {
            RearReserveRoot = CreateStationCanvas("Station_03_RearReserve", 180f);
            BuildStationPlaceholder(RearReserveRoot, "SECTOR 03 // AUXILIARY BAY");
        }

        private void BuildLeftAdmin()
        {
            LeftAdminRoot = CreateStationCanvas("Station_04_LeftAdmin", -90f);

            // Dockable window shell on Sector 04 (LeftAdminRoot) for Robinhood Agent MCP
            var tradingWin = CreateDockableWindowOnParent(
                LeftAdminRoot,
                "RobinhoodSimWindow",
                "ROBINHOOD // AGENT MCP SIM",
                new Vector2(1080f, 660f),
                out RectTransform tradingBody
            );
            TradingWindowBody = tradingBody;
            if (_mgr != null)
                _mgr.allDockableWindows.Add(tradingWin);
        }

        private RectTransform CreateStationCanvas(string stationName, float yawDegrees)
        {
            Transform parent = roomCenter != null ? roomCenter : null;
            GameObject canvasGo = new GameObject(stationName, typeof(RectTransform), typeof(Canvas), typeof(CanvasScaler), typeof(GraphicRaycaster), typeof(CanvasGroup));
            if (parent != null) canvasGo.transform.SetParent(parent, false);

            Canvas canvas = canvasGo.GetComponent<Canvas>();
            canvas.renderMode = RenderMode.WorldSpace;
            canvas.worldCamera = mainCamera;

            // Enable click & scroll raycasting in 3D space
            GraphicRaycaster raycaster = canvasGo.GetComponent<GraphicRaycaster>();
            raycaster.ignoreReversedGraphics = true;

            CanvasGroup cg = canvasGo.GetComponent<CanvasGroup>();
            bool isFront = Mathf.Approximately(yawDegrees, 0f);
            cg.alpha = isFront ? 1f : 0f;
            cg.blocksRaycasts = isFront;
            cg.interactable = isFront;

            RectTransform rt = canvasGo.GetComponent<RectTransform>();
            rt.sizeDelta = new Vector2(1920f, 1080f);
            rt.localScale = Vector3.one * canvasWorldScale;

            // Position on a circle of `roomRadius` around (0,0,0) and face outward from center (toward the orbiting camera)
            Quaternion rot = Quaternion.Euler(0f, yawDegrees, 0f);
            rt.localPosition = rot * (Vector3.forward * roomRadius);
            rt.localRotation = rot;

            return rt;
        }

        private void BuildStationPlaceholder(Transform stationParent, string headerTitle)
        {
            CreateDrawerOnParent(stationParent, "PlaceholderDrawer", headerTitle,
                new Vector2(0.5f, 0.5f), new Vector2(0f, 280f), new Vector2(540f, 64f), out _);
        }

        private void BuildTopControls(Transform parent)
        {
            // Top-Left Model Dropdown (below header rule)
            var ddGo = new GameObject("ModelDropdown", typeof(RectTransform), typeof(Image), typeof(TMP_Dropdown));
            ddGo.transform.SetParent(transform, false);
            var ddRt = ddGo.GetComponent<RectTransform>();
            ddRt.anchorMin = new Vector2(0f, 1f);
            ddRt.anchorMax = new Vector2(0f, 1f);
            ddRt.pivot = new Vector2(0f, 1f);
            ddRt.anchoredPosition = new Vector2(36f, -54f);
            ddRt.sizeDelta = new Vector2(240f, 28f);
            ddGo.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            AddOutline(ddGo);

            var labelGo = new GameObject("Label", typeof(RectTransform), typeof(TextMeshProUGUI));
            labelGo.transform.SetParent(ddGo.transform, false);
            var lRt = labelGo.GetComponent<RectTransform>();
            lRt.anchorMin = Vector2.zero;
            lRt.anchorMax = Vector2.one;
            lRt.offsetMin = new Vector2(10f, 0f);
            lRt.offsetMax = new Vector2(-24f, 0f);
            var lTmp = labelGo.GetComponent<TextMeshProUGUI>();
            lTmp.fontSize = 12f;
            lTmp.alignment = TextAlignmentOptions.MidlineLeft;
            lTmp.color = AriaHudTheme.GoldPrimary;

            var dd = ddGo.GetComponent<TMP_Dropdown>();
            dd.captionText = lTmp;
            dd.options = new List<TMP_Dropdown.OptionData> { new TMP_Dropdown.OptionData("ARIA-27B-Multimodal") };
            _mgr.modelDropdown = dd;

            // Top-Right Zen / Collapse-All Button
            var zenBtn = CreateButton(transform, "ZenToggleBtn", "[HUD // ZEN]",
                new Vector2(1f, 1f), new Vector2(-36f, -54f), new Vector2(120f, 28f));
            zenBtn.onClick.AddListener(_mgr.ToggleZenMode);

            // Top-Right Voice Mute Toggle Button (next to Zen button)
            Button muteBtn = CreateButton(transform, "VoiceMuteBtn", "[VOICE // ON]",
                new Vector2(1f, 1f), new Vector2(-164f, -54f), new Vector2(132f, 28f));
            muteBtn.onClick.AddListener(_mgr.ToggleVoiceMute);
            _mgr.muteButtonLabel = muteBtn.GetComponentInChildren<TextMeshProUGUI>();

            // Mic STT Toggle Button (left of VoiceMuteBtn)
            Button micBtn = CreateButton(transform, "MicToggleBtn", "[MIC // OFF]",
                new Vector2(1f, 1f), new Vector2(-304f, -54f), new Vector2(104f, 28f));
            if (_mgr.voiceRecorder != null)
            {
                micBtn.onClick.AddListener(_mgr.voiceRecorder.ToggleMicListening);
                _mgr.voiceRecorder.micButtonLabel = micBtn.GetComponentInChildren<TextMeshProUGUI>();
            }
            _mgr.micButtonLabel = micBtn.GetComponentInChildren<TextMeshProUGUI>();

            // Reasoning Effort Toggle Button (left of MicToggleBtn)
            Button thinkBtn = CreateButton(transform, "ReasoningEffortBtn", "[THINK // AUTO]",
                new Vector2(1f, 1f), new Vector2(-416f, -54f), new Vector2(124f, 28f));
            thinkBtn.onClick.AddListener(_mgr.CycleReasoningEffort);
            _mgr.reasoningEffortLabel = thinkBtn.GetComponentInChildren<TextMeshProUGUI>();
            _mgr.RefreshReasoningEffortLabel();

            // Stop / Barge-in Button (shifted left of ReasoningEffortBtn)
            Button stopBtn = CreateButton(transform, "StopStreamBtn", "[■ STOP]",
                new Vector2(1f, 1f), new Vector2(-548f, -54f), new Vector2(96f, 28f));
            stopBtn.GetComponent<Image>().color = new Color32(90, 24, 12, 235);
            stopBtn.onClick.AddListener(_mgr.CancelGeneration);
            stopBtn.gameObject.SetActive(false);
            _mgr.stopButton = stopBtn;
        }

        private void BuildSessionsDrawer(Transform parent)
        {
            var panel = CreateDrawerOnParent(parent, "SessionsDrawer", "THREADS // HISTORY",
                new Vector2(0f, 1f), new Vector2(36f, -92f), new Vector2(240f, 260f), out RectTransform body);

            // "+ NEW THREAD" button
            var newBtn = CreateButton(body, "NewThreadBtn", "+ NEW THREAD",
                new Vector2(0.5f, 1f), new Vector2(0f, -6f), new Vector2(220f, 26f));
            newBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            newBtn.onClick.AddListener(_mgr.StartNewConversation);

            var scroll = CreateScrollArea(body, new Vector2(8f, 8f), new Vector2(-8f, -38f), out RectTransform content);
            _mgr.sessionsListContent = content;
            _mgr.allPanels.Add(panel);
        }

        private void BuildRightDrawerColumn(Transform parent)
        {
            var stackGo = new GameObject("RightColumnStack", typeof(RectTransform), typeof(VerticalLayoutGroup), typeof(ContentSizeFitter));
            stackGo.transform.SetParent(parent, false);

            var rt = stackGo.GetComponent<RectTransform>();
            rt.anchorMin = new Vector2(1f, 1f);
            rt.anchorMax = new Vector2(1f, 1f);
            rt.pivot = new Vector2(1f, 1f);
            rt.anchoredPosition = new Vector2(-36f, -92f);
            rt.sizeDelta = new Vector2(260f, 0f);

            var vlg = stackGo.GetComponent<VerticalLayoutGroup>();
            vlg.spacing = 12f; // Gap between Telemetry and Sub-Agents
            vlg.childControlWidth = true;
            vlg.childControlHeight = false; // Let HudCollapsiblePanel + LayoutElement drive height
            vlg.childForceExpandWidth = true;
            vlg.childForceExpandHeight = false;

            stackGo.GetComponent<ContentSizeFitter>().verticalFit = ContentSizeFitter.FitMode.PreferredSize;

            // Build both drawers inside the stack
            BuildTelemetryDrawer(stackGo.transform);
            BuildSubAgentDrawer(stackGo.transform);
        }

        private void BuildTelemetryDrawer(Transform parent)
        {
            var panel = CreateDrawerOnParent(parent, "TelemetryDrawer", "CONTEXT // TELEMETRY",
                new Vector2(1f, 1f), new Vector2(-36f, -92f), new Vector2(260f, 320f), out RectTransform body);

            var statsGo = new GameObject("StatsText", typeof(RectTransform), typeof(TextMeshProUGUI));
            statsGo.transform.SetParent(body, false);

            var sLe = statsGo.AddComponent<LayoutElement>();
            sLe.preferredHeight = 320f;

            var sRt = statsGo.GetComponent<RectTransform>();
            sRt.anchorMin = new Vector2(0f, 1f);
            sRt.anchorMax = new Vector2(1f, 1f);
            sRt.pivot = new Vector2(0.5f, 1f);
            sRt.anchoredPosition = new Vector2(0f, -8f);
            sRt.sizeDelta = new Vector2(-16f, 74f);
            var sTmp = statsGo.GetComponent<TextMeshProUGUI>();
            sTmp.fontSize = 12f;
            sTmp.color = AriaHudTheme.TextWarm;
            sTmp.text = "RAW TOKENS: 0\nCOMPRESSED: 0\nEFFICIENCY: 100%\nPRESSURE: LOW";
            _mgr.telemetrySummaryText = sTmp;

            var compactBtn = CreateButton(body, "CompactNowBtn", "COMPACT NOW",
                new Vector2(0.5f, 1f), new Vector2(0f, -86f), new Vector2(236f, 26f));
            compactBtn.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            compactBtn.onClick.AddListener(_mgr.TriggerCompaction);
            _mgr.compactButton = compactBtn;

            CreateScrollArea(body, new Vector2(8f, 8f), new Vector2(-8f, -118f), out RectTransform segContent);
            _mgr.segmentsListContent = segContent;
            _mgr.allPanels.Add(panel);
        }

        private void BuildSubAgentDrawer(Transform parent)
        {
            var panel = CreateDrawerOnParent(parent, "SubAgentDrawer", "SUB-AGENTS // WORKERS",
                new Vector2(1f, 1f), new Vector2(-36f, -424f), new Vector2(260f, 320f), out RectTransform body);

            var le = panel.gameObject.AddComponent<LayoutElement>();
            le.minHeight = 320f;
            le.preferredHeight = 320f;

            CreateScrollArea(body, new Vector2(8f, 8f), new Vector2(-8f, -8f), out RectTransform workerContent);
            _mgr.subAgentsListContent = workerContent;
            _mgr.onCreateWorkerCard = parent => CreateWorkerCardProcedural(parent);
            _mgr.allPanels.Add(panel);
        }

        private void BuildSubAgentTraceDrawer(Transform parent)
        {
            var panel = CreateDrawerOnParent(parent, "SubAgentTraceDrawer", "WORKER // TRACE LOG",
                new Vector2(1f, 1f), new Vector2(-308f, -424f), new Vector2(360f, 320f), out RectTransform body);

            if (_mgr != null)
                _mgr.allPanels.Remove(panel);

            var headerLabel = panel.transform.Find("Header/Title").GetComponent<TextMeshProUGUI>();
            var headerCloseBtn = panel.transform.Find("Header/ToggleBtn").GetComponent<Button>();
            headerCloseBtn.GetComponentInChildren<TextMeshProUGUI>().text = "[X]";

            CreateScrollArea(body, new Vector2(8f, 8f), new Vector2(-8f, -8f), out RectTransform logContent);

            var logGo = new GameObject("TraceLogText", typeof(RectTransform), typeof(TextMeshProUGUI));
            logGo.transform.SetParent(logContent, false);
            var logTmp = logGo.GetComponent<TextMeshProUGUI>();
            logTmp.fontSize = 11f;
            logTmp.color = AriaHudTheme.TextWarm;
            logTmp.textWrappingMode = TextWrappingModes.Normal;
            logTmp.richText = true;

            _mgr.subAgentTraceDrawer = panel.gameObject;
            _mgr.subAgentTraceHeader = headerLabel;
            _mgr.subAgentTraceBody = logTmp;
            _mgr.subAgentTraceCloseBtn = headerCloseBtn;

            // Hide immediately so it never appears open on boot
            panel.gameObject.SetActive(false);
        }

        private void BuildTranscriptDrawer(Transform parent)
        {
            var panel = CreateDrawerOnParent(parent, "TranscriptDrawer", "STREAM // TRANSCRIPT",
                new Vector2(0f, 0f), new Vector2(36f, 96f), new Vector2(540f, 340f), out RectTransform body);

            var scroll = CreateScrollArea(body, new Vector2(10f, 10f), new Vector2(-10f, -8f), out RectTransform content);
            _mgr.chatScrollRect = scroll;
            _mgr.chatTranscriptContent = content;
            _mgr.allPanels.Add(panel);
        }

        private SubAgentNodeView CreateWorkerCardProcedural(Transform parent)
        {
            var cardGo = new GameObject("WorkerCard", typeof(RectTransform), typeof(Image), typeof(CanvasGroup), typeof(Button), typeof(VerticalLayoutGroup));
            cardGo.transform.SetParent(parent, false);
            cardGo.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            AddOutline(cardGo);

            // In CreateWorkerCardProcedural (AriaHudPanelsBuilder.cs):
            var cardLe = cardGo.AddComponent<LayoutElement>();
            cardLe.minHeight = 68f;

            var vlg = cardGo.GetComponent<VerticalLayoutGroup>();
            vlg.padding = new RectOffset(8, 8, 6, 6);
            vlg.spacing = 4f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandWidth = true;
            vlg.childForceExpandHeight = false;

            var headerRow = new GameObject("HeaderRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            headerRow.transform.SetParent(cardGo.transform, false);
            headerRow.GetComponent<LayoutElement>().minHeight = 20f;
            var hlg = headerRow.GetComponent<HorizontalLayoutGroup>();
            hlg.spacing = 5f;
            hlg.childAlignment = TextAnchor.MiddleLeft;
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            var dotGo = new GameObject("StatusDot", typeof(RectTransform), typeof(Image), typeof(LayoutElement));
            dotGo.transform.SetParent(headerRow.transform, false);
            var dotLe = dotGo.GetComponent<LayoutElement>();
            dotLe.preferredWidth = 8f;
            dotLe.preferredHeight = 4f;
            var titleGo = new GameObject("RoleTitle", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            titleGo.transform.SetParent(headerRow.transform, false);
            titleGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            var titleTmp = titleGo.GetComponent<TextMeshProUGUI>();
            titleTmp.fontSize = 11.5f;
            titleTmp.fontStyle = FontStyles.Bold;
            titleTmp.color = AriaHudTheme.GoldPrimary;
            var pinBtn = CreateButton(headerRow.transform, "PinBtn", "PIN", Vector2.zero, Vector2.zero, new Vector2(32f, 18f));
            var pinLe = pinBtn.gameObject.AddComponent<LayoutElement>();
            pinLe.preferredWidth = 32f;
            pinLe.preferredHeight = 18f;
            var cancelBtn = CreateButton(headerRow.transform, "CancelBtn", "X", Vector2.zero, Vector2.zero, new Vector2(22f, 18f));
            cancelBtn.GetComponent<Image>().color = new Color32(90, 24, 12, 235);
            var cancelLe = cancelBtn.gameObject.AddComponent<LayoutElement>();
            cancelLe.preferredWidth = 22f;
            cancelLe.preferredHeight = 18f;
            // Inside CreateWorkerCardProcedural -> Row 2: Objective Text
            var objGo = new GameObject("ObjectiveText", typeof(RectTransform), typeof(TextMeshProUGUI));
            objGo.transform.SetParent(cardGo.transform, false);
            var objTmp = objGo.GetComponent<TextMeshProUGUI>();
            objTmp.fontSize = 10.5f;
            objTmp.color = AriaHudTheme.TextWarm;
            objTmp.textWrappingMode = TextWrappingModes.Normal;
            objTmp.maxVisibleLines = 3;
            objTmp.overflowMode = TextOverflowModes.Ellipsis;
            var sliderGo = new GameObject("ProgressBar", typeof(RectTransform), typeof(Image), typeof(Slider), typeof(LayoutElement));
            sliderGo.transform.SetParent(cardGo.transform, false);
            sliderGo.GetComponent<Image>().color = new Color32(10, 7, 4, 255);
            var sliderLe = sliderGo.GetComponent<LayoutElement>();
            sliderLe.minHeight = 5f;
            sliderLe.preferredHeight = 5f;
            var fillArea = new GameObject("FillArea", typeof(RectTransform));
            fillArea.transform.SetParent(sliderGo.transform, false);
            var faRt = fillArea.GetComponent<RectTransform>();
            faRt.anchorMin = Vector2.zero;
            faRt.anchorMax = Vector2.one;
            faRt.offsetMin = Vector2.zero;
            faRt.offsetMax = Vector2.zero;
            var fillGo = new GameObject("Fill", typeof(RectTransform), typeof(Image));
            fillGo.transform.SetParent(fillArea.transform, false);
            var fillRt = fillGo.GetComponent<RectTransform>();
            fillRt.anchorMin = Vector2.zero;
            fillRt.anchorMax = Vector2.one;
            fillRt.offsetMin = Vector2.zero;
            fillRt.offsetMax = Vector2.zero;
            var slider = sliderGo.GetComponent<Slider>();
            slider.interactable = false;
            slider.transition = Selectable.Transition.None;
            slider.fillRect = fillRt;
            var footerRow = new GameObject("FooterRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            footerRow.transform.SetParent(cardGo.transform, false);
            footerRow.GetComponent<LayoutElement>().minHeight = 16f;
            var flg = footerRow.GetComponent<HorizontalLayoutGroup>();
            flg.spacing = 4f;
            flg.childControlWidth = true;
            flg.childControlHeight = true;
            flg.childForceExpandWidth = false;
            var stepGo = new GameObject("CurrentStep", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            stepGo.transform.SetParent(footerRow.transform, false);
            stepGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            var stepTmp = stepGo.GetComponent<TextMeshProUGUI>();
            stepTmp.fontSize = 9.5f;
            stepTmp.color = new Color32(195, 165, 120, 255);
            stepTmp.overflowMode = TextOverflowModes.Ellipsis;
            stepTmp.textWrappingMode = TextWrappingModes.NoWrap;
            var statsGo = new GameObject("TelemetryStats", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            statsGo.transform.SetParent(footerRow.transform, false);
            statsGo.GetComponent<LayoutElement>().preferredWidth = 105f;
            var statsTmp = statsGo.GetComponent<TextMeshProUGUI>();
            statsTmp.fontSize = 9.5f;
            statsTmp.alignment = TextAlignmentOptions.MidlineRight;
            statsTmp.color = AriaHudTheme.TextWarm;
            statsTmp.textWrappingMode = TextWrappingModes.NoWrap;
            var view = cardGo.AddComponent<SubAgentNodeView>();
            view.BindProceduralReferences(
            titleTmp, objTmp, stepTmp, statsTmp,
            slider, fillGo.GetComponent<Image>(), dotGo.GetComponent<Image>(),
            cardGo.GetComponent<CanvasGroup>(), cardGo.GetComponent<Button>(), cancelBtn, pinBtn
            );
            return view;
        }

        // --- UI Primitives ---

        public HudDockableWindow CreateDockableWindowOnParent(Transform parent, string name, string title, Vector2 expandedSize, out RectTransform bodyRt)
        {
            float dockY = -92f - (_leftDockCount * 40f);
            _leftDockCount++;

            GameObject root = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(HudDockableWindow));
            root.transform.SetParent(parent, false);
            root.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            AddOutline(root, bright: true);

            // Header Bar
            GameObject header = new GameObject("Header", typeof(RectTransform), typeof(Image));
            header.transform.SetParent(root.transform, false);
            RectTransform hRt = header.GetComponent<RectTransform>();
            hRt.anchorMin = new Vector2(0f, 1f);
            hRt.anchorMax = new Vector2(1f, 1f);
            hRt.pivot = new Vector2(0.5f, 1f);
            hRt.anchoredPosition = Vector2.zero;
            hRt.sizeDelta = new Vector2(0f, 32f);
            header.GetComponent<Image>().color = AriaHudTheme.HeaderBgSolid;

            GameObject titleGo = new GameObject("Title", typeof(RectTransform), typeof(TextMeshProUGUI));
            titleGo.transform.SetParent(header.transform, false);
            RectTransform tRt = titleGo.GetComponent<RectTransform>();
            tRt.anchorMin = Vector2.zero;
            tRt.anchorMax = Vector2.one;
            tRt.offsetMin = new Vector2(10f, 0f);
            tRt.offsetMax = new Vector2(-84f, 0f);
            TextMeshProUGUI tTmp = titleGo.GetComponent<TextMeshProUGUI>();
            tTmp.fontSize = 11.5f;
            tTmp.fontStyle = FontStyles.Bold;
            tTmp.alignment = TextAlignmentOptions.MidlineLeft;
            tTmp.overflowMode = TextOverflowModes.Ellipsis;
            tTmp.textWrappingMode = TextWrappingModes.NoWrap;
            tTmp.color = AriaHudTheme.GoldPrimary;
            tTmp.text = title;

            // Expand / Dock Button
            Button toggleBtn = CreateButton(header.transform, "WindowToggleBtn", "[OPEN]",
                new Vector2(1f, 0.5f), new Vector2(-6f, 0f), new Vector2(72f, 22f));
            toggleBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);

            // Body Container
            GameObject body = new GameObject("Body", typeof(RectTransform), typeof(CanvasGroup));
            body.transform.SetParent(root.transform, false);
            bodyRt = body.GetComponent<RectTransform>();
            bodyRt.anchorMin = Vector2.zero;
            bodyRt.anchorMax = Vector2.one;
            bodyRt.offsetMin = Vector2.zero;
            bodyRt.offsetMax = new Vector2(0f, -32f);

            HudDockableWindow win = root.GetComponent<HudDockableWindow>();
            win.windowTitle = title;
            win.dockedAnchor = new Vector2(0f, 1f);
            win.dockedPosition = new Vector2(36f, dockY);
            win.dockedSize = new Vector2(300f, 32f);
            win.expandedAnchor = new Vector2(0.5f, 0.5f);
            win.expandedPosition = new Vector2(0f, -10f);
            win.expandedSize = expandedSize;
            win.bodyContainer = bodyRt;
            win.bodyCanvasGroup = body.GetComponent<CanvasGroup>();
            win.toggleLabel = toggleBtn.GetComponentInChildren<TextMeshProUGUI>();
            toggleBtn.onClick.AddListener(win.Toggle);
            win.SetExpanded(false, instant: true);

            return win;
        }

        public HudCollapsiblePanel CreateDrawer(string name, string title, Vector2 anchor, Vector2 pos, Vector2 size, out RectTransform bodyRt)
        {
            return CreateDrawerOnParent(transform, name, title, anchor, pos, size, out bodyRt);
        }

        public HudCollapsiblePanel CreateDrawerOnParent(Transform parent, string name, string title, Vector2 anchor, Vector2 pos, Vector2 size, out RectTransform bodyRt)
        {
            GameObject root = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(HudCollapsiblePanel));
            root.transform.SetParent(parent, false);
            RectTransform rt = root.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = anchor;
            rt.anchoredPosition = pos;
            rt.sizeDelta = size;
            root.GetComponent<Image>().color = AriaHudTheme.PanelBg;
            AddOutline(root);

            // Header Bar
            GameObject header = new GameObject("Header", typeof(RectTransform), typeof(Image));
            header.transform.SetParent(root.transform, false);
            RectTransform hRt = header.GetComponent<RectTransform>();
            hRt.anchorMin = new Vector2(0f, 1f);
            hRt.anchorMax = new Vector2(1f, 1f);
            hRt.pivot = new Vector2(0.5f, 1f);
            hRt.anchoredPosition = Vector2.zero;
            hRt.sizeDelta = new Vector2(0f, 30f);
            header.GetComponent<Image>().color = AriaHudTheme.HeaderBg;

            GameObject titleGo = new GameObject("Title", typeof(RectTransform), typeof(TextMeshProUGUI));
            titleGo.transform.SetParent(header.transform, false);
            RectTransform tRt = titleGo.GetComponent<RectTransform>();
            tRt.anchorMin = Vector2.zero;
            tRt.anchorMax = Vector2.one;
            tRt.offsetMin = new Vector2(10f, 0f);
            tRt.offsetMax = new Vector2(-36f, 0f);
            TextMeshProUGUI tTmp = titleGo.GetComponent<TextMeshProUGUI>();
            tTmp.fontSize = 12f;
            tTmp.fontStyle = FontStyles.Bold;
            tTmp.alignment = TextAlignmentOptions.MidlineLeft;
            tTmp.color = AriaHudTheme.GoldPrimary;
            tTmp.text = title;

            // Minimize / Maximize Button
            Button toggleBtn = CreateButton(header.transform, "ToggleBtn", "[-]",
                new Vector2(1f, 0.5f), new Vector2(-4f, 0f), new Vector2(28f, 22f));
            toggleBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);

            // Body Container
            GameObject body = new GameObject("Body", typeof(RectTransform), typeof(CanvasGroup));
            body.transform.SetParent(root.transform, false);
            bodyRt = body.GetComponent<RectTransform>();
            bodyRt.anchorMin = Vector2.zero;
            bodyRt.anchorMax = Vector2.one;
            bodyRt.offsetMin = Vector2.zero;
            bodyRt.offsetMax = new Vector2(0f, -30f);

            HudCollapsiblePanel panel = root.GetComponent<HudCollapsiblePanel>();
            panel.panelTitle = title;
            panel.expandedSize = size;
            panel.bodyContainer = bodyRt;
            panel.bodyCanvasGroup = body.GetComponent<CanvasGroup>();
            panel.toggleLabel = toggleBtn.GetComponentInChildren<TextMeshProUGUI>();
            toggleBtn.onClick.AddListener(panel.Toggle);
            panel.startMinimized = true;
            panel.SetMinimized(true, true);

            return panel;
        }
        
        public ScrollRect CreateScrollArea(Transform parent, Vector2 offsetMin, Vector2 offsetMax, out RectTransform contentRt)
        {
            GameObject scrollGo = new GameObject("ScrollView", typeof(RectTransform), typeof(ScrollRect), typeof(RectMask2D));
            scrollGo.transform.SetParent(parent, false);
            RectTransform sRt = scrollGo.GetComponent<RectTransform>();
            sRt.anchorMin = Vector2.zero;
            sRt.anchorMax = Vector2.one;
            sRt.offsetMin = offsetMin;
            sRt.offsetMax = offsetMax;

            GameObject content = new GameObject("Content", typeof(RectTransform), typeof(VerticalLayoutGroup), typeof(ContentSizeFitter));
            content.transform.SetParent(scrollGo.transform, false);
            contentRt = content.GetComponent<RectTransform>();
            contentRt.anchorMin = new Vector2(0f, 1f);
            contentRt.anchorMax = new Vector2(1f, 1f);
            contentRt.pivot = new Vector2(0.5f, 1f);
            contentRt.sizeDelta = Vector2.zero;

            VerticalLayoutGroup vlg = content.GetComponent<VerticalLayoutGroup>();
            vlg.spacing = 6f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandHeight = false;

            content.GetComponent<ContentSizeFitter>().verticalFit = ContentSizeFitter.FitMode.PreferredSize;

            ScrollRect sr = scrollGo.GetComponent<ScrollRect>();
            sr.viewport = sRt;
            sr.content = contentRt;
            sr.horizontal = false;
            sr.movementType = ScrollRect.MovementType.Clamped;
            sr.scrollSensitivity = 45f; // Increases mouse-wheel scroll speed (default is 1f)
            return sr;
        }

        public Button CreateButton(Transform parent, string name, string label, Vector2 anchor, Vector2 pos, Vector2 size)
        {
            GameObject go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(Button));
            go.transform.SetParent(parent, false);
            RectTransform rt = go.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = anchor;
            rt.anchoredPosition = pos;
            rt.sizeDelta = size;
            go.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            AddOutline(go);

            GameObject txtGo = new GameObject("Text", typeof(RectTransform), typeof(TextMeshProUGUI));
            txtGo.transform.SetParent(go.transform, false);
            RectTransform tRt = txtGo.GetComponent<RectTransform>();
            tRt.anchorMin = Vector2.zero;
            tRt.anchorMax = Vector2.one;
            tRt.offsetMin = Vector2.zero;
            tRt.offsetMax = Vector2.zero;
            TextMeshProUGUI tmp = txtGo.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = 11.5f;
            tmp.fontStyle = FontStyles.Bold;
            tmp.alignment = TextAlignmentOptions.Center;
            tmp.color = AriaHudTheme.GoldPrimary;
            tmp.text = label;

            return go.GetComponent<Button>();
        }

        private void AddOutline(GameObject go, bool bright = false)
        {
            Outline ol = go.AddComponent<Outline>();
            ol.effectColor = bright ? AriaHudTheme.GoldBorderBright : AriaHudTheme.GoldBorder;
            ol.effectDistance = new Vector2(1f, -1f);
        }
    }
}