using System;
using System.Collections;
using System.Collections.Generic;
using TMPro;
using UnityEngine;
using UnityEngine.Networking;
using UnityEngine.UI;

namespace ARIA.HUD
{
    public class AriaStackDashboardController : MonoBehaviour
    {
        [Header("References")]
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;
        [SerializeField] private AriaRoomNavigator roomNavigator;
        [SerializeField] private AriaHudFeatureManager featureManager;

        [Header("Backend Endpoint")]
        [SerializeField] private string metricsUrl = "http://localhost:8001/system/metrics";
        [SerializeField] private float pollIntervalSeconds = 2.5f;

        [Header("Dynamic Panel Sizing")]
        [SerializeField] private float minPanelHeight = 320f;
        [SerializeField] private float maxPanelHeight = 820f;

        private CanvasGroup _stationLockoutGroup;
        private HudCollapsiblePanel _unifiedPanel;
        private RectTransform _unifiedRect;
        private RectTransform _scrollContent;

        private TextMeshProUGUI _inferenceBodyText;
        private Slider _kvCacheSlider;
        private RectTransform _slotsContainer;
        private TextMeshProUGUI _memoryBodyText;
        private TextMeshProUGUI _meshMatrixText;
        private bool _backendReachable;


        private readonly Dictionary<int, SlotCardView> _slotCards = new Dictionary<int, SlotCardView>();

        private class SlotCardView
        {
            public GameObject root;
            public Image statusDot;
            public TextMeshProUGUI titleText;
            public TextMeshProUGUI stateText;
            public TextMeshProUGUI kvText;
            public Slider kvSlider;
            public Image kvFill;
        }

        [Serializable]
        private class MetricsResponse
        {
            public InferenceInfo inference;
            public VectorStoreInfo vector_store;
            public List<ServiceProbe> services;
        }

        [Serializable]
        private class SlotInfo
        {
            public int id;
            public bool busy;
            public string status;
            public int kv_tokens;
            public int n_ctx;
        }

        [Serializable]
        private class InferenceInfo
        {
            public bool online;
            public string model;
            public string state;
            public int slots_active;
            public int slots_total;
            public int kv_tokens;
            public int kv_max;
            public List<SlotInfo> slots;
        }

        [Serializable]
        private class VectorStoreInfo
        {
            public bool online;
            public int collections;
            public int total_points;
            public List<string> details;
        }

        [Serializable]
        private class ServiceProbe
        {
            public string name;
            public string status;
            public bool online;
            public float latency_ms;
        }

        private IEnumerator Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (featureManager == null) featureManager = GetComponent<AriaHudFeatureManager>();

            // Wait for BuildSecondarySectorsRoutine frame 1 to create RightDashboardsRoot
            while (panelsBuilder != null && panelsBuilder.RightDashboardsRoot == null)
                yield return null;

            if (panelsBuilder == null || panelsBuilder.RightDashboardsRoot == null) yield break;

            Transform oldPlaceholder = panelsBuilder.RightDashboardsRoot.Find("PlaceholderDrawer");
            if (oldPlaceholder != null) Destroy(oldPlaceholder.gameObject);

            BuildRightDashboards(panelsBuilder.RightDashboardsRoot);
            ApplyConnectionLockout(false);
            StartCoroutine(PollMetricsLoop());
        }
        /*
        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (featureManager == null) featureManager = GetComponent<AriaHudFeatureManager>();
            if (panelsBuilder == null || panelsBuilder.RightDashboardsRoot == null) return;

            Transform oldPlaceholder = panelsBuilder.RightDashboardsRoot.Find("PlaceholderDrawer");
            if (oldPlaceholder != null) Destroy(oldPlaceholder.gameObject);

            BuildRightDashboards(panelsBuilder.RightDashboardsRoot);
            ApplyConnectionLockout(false);
            StartCoroutine(PollMetricsLoop());
        }
        */
        private void Update()
        {
            bool mainHudConnected = featureManager != null &&
                                    featureManager.interactiveHudGroup != null &&
                                    featureManager.interactiveHudGroup.interactable;

            ApplyConnectionLockout(mainHudConnected && _backendReachable);
        }

        private void ApplyConnectionLockout(bool isConnected)
        {
            if (_stationLockoutGroup == null) return;
            _stationLockoutGroup.interactable = isConnected;
            _stationLockoutGroup.blocksRaycasts = isConnected;
            _stationLockoutGroup.alpha = isConnected ? 1f : 0.45f;
        }

        private void BuildRightDashboards(RectTransform parent)
        {
            var lockoutGo = new GameObject("RightStationInteractiveGroup", typeof(RectTransform), typeof(CanvasGroup));
            lockoutGo.transform.SetParent(parent, false);
            var lockRt = lockoutGo.GetComponent<RectTransform>();
            lockRt.anchorMin = Vector2.zero;
            lockRt.anchorMax = Vector2.one;
            lockRt.offsetMin = Vector2.zero;
            lockRt.offsetMax = Vector2.zero;
            _stationLockoutGroup = lockoutGo.GetComponent<CanvasGroup>();

            // Unified Outer Collapsible Container
            _unifiedPanel = panelsBuilder.CreateDrawerOnParent(
                lockoutGo.transform,
                "UnifiedStackTelemetryDrawer",
                "STACK // SYSTEM TELEMETRY",
                new Vector2(0f, 1f),
                new Vector2(36f, -92f),
                new Vector2(490f, 520f),
                out RectTransform unifiedBody
            );
            _unifiedRect = _unifiedPanel.GetComponent<RectTransform>();
            if (featureManager != null)
                featureManager.allPanels.Add(_unifiedPanel);

            panelsBuilder.CreateScrollArea(unifiedBody, new Vector2(10f, 10f), new Vector2(-10f, -8f), out _scrollContent);
            var vlg = _scrollContent.GetComponent<VerticalLayoutGroup>();
            vlg.padding = new RectOffset(4, 4, 4, 8);
            vlg.spacing = 8f;

            // --- Sub-Card 1: Inference & Per-Slot Workers ---
            RectTransform infCardBody = CreateCollapsibleSubCard(_scrollContent, "INFERENCE // LLAMA-CPP", true);
            _inferenceBodyText = CreateFlowText(infCardBody,
                "MODEL: AWAITING CONNECTION...\nSTATE: OFFLINE\nACTIVE SLOTS: 0 / 0\nTOTAL KV CACHE: 0 / 0 TOKENS");
            _kvCacheSlider = CreateFlowProgressBar(infCardBody, 10f);

            var slotsGo = new GameObject("SlotsWorkerContainer", typeof(RectTransform), typeof(VerticalLayoutGroup));
            slotsGo.transform.SetParent(infCardBody, false);
            _slotsContainer = slotsGo.GetComponent<RectTransform>();
            var slotsVlg = slotsGo.GetComponent<VerticalLayoutGroup>();
            slotsVlg.spacing = 6f;
            slotsVlg.childControlWidth = true;
            slotsVlg.childControlHeight = true;
            slotsVlg.childForceExpandWidth = true;
            slotsVlg.childForceExpandHeight = false;

            // --- Sub-Card 2: Memory & Vector Stores ---
            RectTransform memCardBody = CreateCollapsibleSubCard(_scrollContent, "MEMORY // QDRANT VECTORS", true);
            _memoryBodyText = CreateFlowText(memCardBody,
                "QDRANT: AWAITING CONNECTION...\nCOLLECTIONS: 0\nTOTAL VECTORS: 0");

            // --- Sub-Card 3: Mesh Service Health ---
            RectTransform meshCardBody = CreateCollapsibleSubCard(_scrollContent, "MESH // SERVICE HEALTH", true);
            _meshMatrixText = CreateFlowText(meshCardBody,
                "PROBING AI-PLATFORM-MESH CONTAINERS...");

            // Quick Sector Navigation in Bottom-Right
            HudCollapsiblePanel navPanel = panelsBuilder.CreateDrawerOnParent(
                lockoutGo.transform,
                "SectorNavDrawer",
                "ROOM // SECTOR JUMP",
                new Vector2(1f, 0f),
                new Vector2(-36f, 96f),
                new Vector2(440f, 210f),
                out RectTransform navBody
            );
            if (featureManager != null)
                featureManager.allPanels.Add(navPanel);

            var btnCore = panelsBuilder.CreateButton(navBody, "JumpCoreBtn", "[01] CORE INTERFACE (0°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -14f), new Vector2(400f, 34f));
            btnCore.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnCore.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.FrontCore); });

            var btnAdmin = panelsBuilder.CreateButton(navBody, "JumpAdminBtn", "[04] ADMIN CONSOLE (-90°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -56f), new Vector2(400f, 34f));
            btnAdmin.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnAdmin.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.LeftAdmin); });

            var btnRear = panelsBuilder.CreateButton(navBody, "JumpRearBtn", "[03] AUXILIARY BAY (180°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -98f), new Vector2(400f, 34f));
            btnRear.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnRear.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.RearReserve); });

            ResizeUnifiedPanel();
        }

        private RectTransform CreateCollapsibleSubCard(Transform parent, string title, bool startExpanded)
        {
            var cardGo = new GameObject($"SubCard_{title}", typeof(RectTransform), typeof(Image), typeof(Outline), typeof(VerticalLayoutGroup));
            cardGo.transform.SetParent(parent, false);
            cardGo.GetComponent<Image>().color = AriaHudTheme.CardBg;
            var ol = cardGo.GetComponent<Outline>();
            ol.effectColor = AriaHudTheme.GoldBorder;
            ol.effectDistance = new Vector2(1f, -1f);

            var vlg = cardGo.GetComponent<VerticalLayoutGroup>();
            vlg.padding = new RectOffset(0, 0, 0, 0);
            vlg.spacing = 0f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandWidth = true;
            vlg.childForceExpandHeight = false;

            // Header Bar
            var headerGo = new GameObject("SubHeader", typeof(RectTransform), typeof(Image), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            headerGo.transform.SetParent(cardGo.transform, false);
            headerGo.GetComponent<Image>().color = AriaHudTheme.SubHeaderBg;
            headerGo.GetComponent<LayoutElement>().minHeight = 26f;

            var hlg = headerGo.GetComponent<HorizontalLayoutGroup>();
            hlg.padding = new RectOffset(10, 6, 2, 2);
            hlg.spacing = 6f;
            hlg.childAlignment = TextAnchor.MiddleLeft;
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            var titleGo = new GameObject("Title", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            titleGo.transform.SetParent(headerGo.transform, false);
            titleGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            var titleTmp = titleGo.GetComponent<TextMeshProUGUI>();
            titleTmp.fontSize = 11.5f;
            titleTmp.fontStyle = FontStyles.Bold;
            titleTmp.color = AriaHudTheme.GoldPrimary;
            titleTmp.text = title;

            Button toggleBtn = panelsBuilder.CreateButton(headerGo.transform, "ToggleBtn", startExpanded ? "[-]" : "[+]",
                Vector2.zero, Vector2.zero, new Vector2(28f, 20f));
            var btnLe = toggleBtn.gameObject.AddComponent<LayoutElement>();
            btnLe.preferredWidth = 28f;
            btnLe.preferredHeight = 20f;
            TextMeshProUGUI toggleLabel = toggleBtn.GetComponentInChildren<TextMeshProUGUI>();

            // Collapsible Body
            var bodyGo = new GameObject("SubBody", typeof(RectTransform), typeof(VerticalLayoutGroup));
            bodyGo.transform.SetParent(cardGo.transform, false);
            var bodyVlg = bodyGo.GetComponent<VerticalLayoutGroup>();
            bodyVlg.padding = new RectOffset(10, 10, 8, 8);
            bodyVlg.spacing = 6f;
            bodyVlg.childControlWidth = true;
            bodyVlg.childControlHeight = true;
            bodyVlg.childForceExpandWidth = true;
            bodyVlg.childForceExpandHeight = false;

            bodyGo.SetActive(startExpanded);

            bool expanded = startExpanded;
            toggleBtn.onClick.AddListener(() =>
            {
                expanded = !expanded;
                bodyGo.SetActive(expanded);
                if (toggleLabel != null) toggleLabel.text = expanded ? "[-]" : "[+]";
                ResizeUnifiedPanel();
            });

            return bodyGo.GetComponent<RectTransform>();
        }

        private IEnumerator PollMetricsLoop()
        {
            while (true)
            {
                bool isVisible = panelsBuilder != null &&
                                 panelsBuilder.RightDashboardsRoot != null &&
                                 panelsBuilder.RightDashboardsRoot.gameObject.activeInHierarchy;

                if (isVisible)
                {
                    using (UnityWebRequest req = UnityWebRequest.Get(metricsUrl))
                    {
                        req.timeout = 3;
                        yield return req.SendWebRequest();

                        if (req.result == UnityWebRequest.Result.Success)
                        {
                            try
                            {
                                MetricsResponse data = JsonUtility.FromJson<MetricsResponse>(req.downloadHandler.text);
                                _backendReachable = true;
                                ApplyMetricsToUI(data);
                            }
                            catch (Exception ex)
                            {
                                _backendReachable = false;
                                Debug.LogWarning($"[ARIA Metrics] Parse error: {ex.Message}");
                            }
                        }
                        else
                        {
                            _backendReachable = false;
                            if (_meshMatrixText != null)
                                _meshMatrixText.text = $"<color=#FF6B4A>BACKEND UNREACHABLE</color>\n{metricsUrl}\n{req.error}";
                        }
                    }
                }

                yield return new WaitForSeconds(pollIntervalSeconds);
            }
        }

        private void ApplyMetricsToUI(MetricsResponse data)
        {
            if (data == null) return;

            if (data.inference != null && _inferenceBodyText != null)
            {
                string stateColor = data.inference.online ? "#7CFF8A" : "#FF6B4A";
                float kvRatio = data.inference.kv_max > 0
                    ? Mathf.Clamp01((float)data.inference.kv_tokens / data.inference.kv_max)
                    : 0f;

                _inferenceBodyText.text =
                    $"<b>MODEL:</b> {data.inference.model}\n" +
                    $"<b>STATE:</b> <color={stateColor}>{data.inference.state}</color>  |  <b>SLOTS:</b> {data.inference.slots_active} / {data.inference.slots_total}\n" +
                    $"<b>TOTAL KV:</b> {data.inference.kv_tokens:N0} / {data.inference.kv_max:N0} tok ({kvRatio * 100f:F1}%)";

                if (_kvCacheSlider != null) _kvCacheSlider.value = kvRatio;

                UpdateSlotWorkerCards(data.inference.slots);
            }

            if (data.vector_store != null && _memoryBodyText != null)
            {
                string qColor = data.vector_store.online ? "#7CFF8A" : "#FF6B4A";
                string breakdown = (data.vector_store.details != null && data.vector_store.details.Count > 0)
                    ? "\n<b>COLLECTIONS:</b>\n- " + string.Join("\n- ", data.vector_store.details)
                    : "\n<i>No active collections reported.</i>";

                _memoryBodyText.text =
                    $"<b>QDRANT:</b> <color={qColor}>{(data.vector_store.online ? "ONLINE" : "OFFLINE")}</color>\n" +
                    $"<b>COUNT:</b> {data.vector_store.collections}  |  <b>TOTAL VECTORS:</b> {data.vector_store.total_points:N0}" +
                    breakdown;
            }

            if (data.services != null && _meshMatrixText != null)
            {
                List<string> lines = new List<string>();
                foreach (var svc in data.services)
                {
                    string badge = svc.online
                        ? $"<color=#7CFF8A>[ONLINE]</color> ({svc.latency_ms:F0} ms)"
                        : "<color=#FF6B4A>[OFFLINE]</color>";
                    lines.Add($"<b>{svc.name}</b>  {badge}");
                }
                _meshMatrixText.text = string.Join("\n", lines);
            }

            ResizeUnifiedPanel();
        }

        private void UpdateSlotWorkerCards(List<SlotInfo> slots)
        {
            if (_slotsContainer == null) return;

            if (slots == null || slots.Count == 0)
            {
                foreach (var kvp in _slotCards)
                    if (kvp.Value.root != null) Destroy(kvp.Value.root);
                _slotCards.Clear();
                return;
            }

            HashSet<int> activeIds = new HashSet<int>();
            foreach (var slot in slots)
            {
                activeIds.Add(slot.id);
                if (!_slotCards.TryGetValue(slot.id, out SlotCardView card) || card.root == null)
                {
                    card = CreateSlotWorkerCard(_slotsContainer, slot.id);
                    _slotCards[slot.id] = card;
                }

                float ratio = slot.n_ctx > 0 ? Mathf.Clamp01((float)slot.kv_tokens / slot.n_ctx) : 0f;
                Color32 accent = slot.busy
                    ? new Color32(52, 211, 153, 255)   // Emerald when actively generating
                    : new Color32(168, 130, 82, 255);  // Muted amber when idle

                card.statusDot.color = accent;
                card.kvFill.color = accent;
                card.titleText.text = $"SLOT #{slot.id:00}";
                card.stateText.text = slot.busy ? "<color=#34D399>GENERATING</color>" : "<color=#9E7B4F>IDLE</color>";
                card.kvText.text = $"KV: {slot.kv_tokens:N0} / {slot.n_ctx:N0} ({ratio * 100f:F0}%)";
                card.kvSlider.value = ratio;
            }

            // Remove stale slot cards if slot count shrinks
            List<int> toRemove = new List<int>();
            foreach (var kvp in _slotCards)
            {
                if (!activeIds.Contains(kvp.Key))
                {
                    if (kvp.Value.root != null) Destroy(kvp.Value.root);
                    toRemove.Add(kvp.Key);
                }
            }
            foreach (int id in toRemove) _slotCards.Remove(id);
        }

        private SlotCardView CreateSlotWorkerCard(Transform parent, int slotId)
        {
            var cardGo = new GameObject($"SlotWorker_{slotId}", typeof(RectTransform), typeof(Image), typeof(Outline), typeof(VerticalLayoutGroup));
            cardGo.transform.SetParent(parent, false);
            cardGo.GetComponent<Image>().color = AriaHudTheme.SlotCardBg;
            var ol = cardGo.GetComponent<Outline>();
            ol.effectColor = new Color32(120, 72, 24, 150);
            ol.effectDistance = new Vector2(1f, -1f);

            var vlg = cardGo.GetComponent<VerticalLayoutGroup>();
            vlg.padding = new RectOffset(8, 8, 5, 5);
            vlg.spacing = 4f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandWidth = true;
            vlg.childForceExpandHeight = false;

            // Top Row: Status Dot + Slot # + State + KV readout
            var rowGo = new GameObject("TopRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            rowGo.transform.SetParent(cardGo.transform, false);
            rowGo.GetComponent<LayoutElement>().minHeight = 18f;

            var hlg = rowGo.GetComponent<HorizontalLayoutGroup>();
            hlg.spacing = 6f;
            hlg.childAlignment = TextAnchor.MiddleLeft;
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            var dotGo = new GameObject("Dot", typeof(RectTransform), typeof(Image), typeof(LayoutElement));
            dotGo.transform.SetParent(rowGo.transform, false);
            var dotLe = dotGo.GetComponent<LayoutElement>();
            dotLe.preferredWidth = 8f;
            dotLe.preferredHeight = 8f;

            var titleGo = new GameObject("SlotTitle", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            titleGo.transform.SetParent(rowGo.transform, false);
            titleGo.GetComponent<LayoutElement>().preferredWidth = 76f;
            var titleTmp = titleGo.GetComponent<TextMeshProUGUI>();
            titleTmp.fontSize = 11f;
            titleTmp.fontStyle = FontStyles.Bold;
            titleTmp.color = AriaHudTheme.GoldPrimary;

            var stateGo = new GameObject("SlotState", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            stateGo.transform.SetParent(rowGo.transform, false);
            stateGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            var stateTmp = stateGo.GetComponent<TextMeshProUGUI>();
            stateTmp.fontSize = 10.5f;
            stateTmp.fontStyle = FontStyles.Bold;
            stateTmp.richText = true;

            var kvGo = new GameObject("SlotKv", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            kvGo.transform.SetParent(rowGo.transform, false);
            kvGo.GetComponent<LayoutElement>().preferredWidth = 165f;
            var kvTmp = kvGo.GetComponent<TextMeshProUGUI>();
            kvTmp.fontSize = 10.5f;
            kvTmp.alignment = TextAlignmentOptions.MidlineRight;
            kvTmp.color = AriaHudTheme.TextWarm;

            Slider slider = CreateFlowProgressBar(cardGo.transform, 5f);
            Image fillImg = slider.fillRect.GetComponent<Image>();

            return new SlotCardView
            {
                root = cardGo,
                statusDot = dotGo.GetComponent<Image>(),
                titleText = titleTmp,
                stateText = stateTmp,
                kvText = kvTmp,
                kvSlider = slider,
                kvFill = fillImg
            };
        }

        private void ResizeUnifiedPanel()
        {
            if (_unifiedPanel == null || _unifiedRect == null || _scrollContent == null) return;

            Canvas.ForceUpdateCanvases();
            LayoutRebuilder.ForceRebuildLayoutImmediate(_scrollContent);

            float desiredHeight = Mathf.Clamp(_scrollContent.rect.height + 54f, minPanelHeight, maxPanelHeight);
            float width = _unifiedPanel.expandedSize.x;

            _unifiedPanel.expandedSize = new Vector2(width, desiredHeight);

            if (_unifiedRect.sizeDelta.y > 40f)
            {
                _unifiedRect.sizeDelta = new Vector2(width, desiredHeight);
            }
        }

        private TextMeshProUGUI CreateFlowText(Transform parent, string initialText)
        {
            var go = new GameObject("SectionBodyText", typeof(RectTransform), typeof(TextMeshProUGUI));
            go.transform.SetParent(parent, false);

            var tmp = go.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = 12f;
            tmp.lineSpacing = 3f;
            tmp.color = AriaHudTheme.TextWarm;
            tmp.richText = true;
            tmp.textWrappingMode = TextWrappingModes.Normal;
            tmp.text = initialText;
            return tmp;
        }

        private Slider CreateFlowProgressBar(Transform parent, float height)
        {
            var bgGo = new GameObject("KvBarBg", typeof(RectTransform), typeof(Image), typeof(Slider), typeof(LayoutElement));
            bgGo.transform.SetParent(parent, false);
            bgGo.GetComponent<Image>().color = new Color32(10, 7, 4, 255);
            var le = bgGo.GetComponent<LayoutElement>();
            le.minHeight = height;
            le.preferredHeight = height;

            var fillArea = new GameObject("FillArea", typeof(RectTransform));
            fillArea.transform.SetParent(bgGo.transform, false);
            var faRt = fillArea.GetComponent<RectTransform>();
            faRt.anchorMin = Vector2.zero;
            faRt.anchorMax = Vector2.one;
            faRt.offsetMin = new Vector2(1f, 1f);
            faRt.offsetMax = new Vector2(-1f, -1f);

            var fillGo = new GameObject("Fill", typeof(RectTransform), typeof(Image));
            fillGo.transform.SetParent(fillArea.transform, false);
            var fillRt = fillGo.GetComponent<RectTransform>();
            fillRt.anchorMin = Vector2.zero;
            fillRt.anchorMax = Vector2.one;
            fillRt.offsetMin = Vector2.zero;
            fillRt.offsetMax = Vector2.zero;
            fillGo.GetComponent<Image>().color = AriaHudTheme.GoldPrimary;

            var slider = bgGo.GetComponent<Slider>();
            slider.interactable = false;
            slider.transition = Selectable.Transition.None;
            slider.fillRect = fillRt;
            slider.value = 0f;
            return slider;
        }
    }
}
