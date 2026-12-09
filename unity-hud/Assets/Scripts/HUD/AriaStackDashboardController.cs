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

        [Header("Backend Endpoint")]
        [SerializeField] private string metricsUrl = "http://localhost:8001/system/metrics";
        [SerializeField] private float pollIntervalSeconds = 2.5f;

        private static readonly Color32 GoldPrimary = new Color32(232, 155, 60, 255);
        private static readonly Color32 TextWarm = new Color32(245, 214, 168, 255);

        private TextMeshProUGUI _inferenceBodyText;
        private Slider _kvCacheSlider;
        private TextMeshProUGUI _memoryBodyText;
        private TextMeshProUGUI _meshMatrixText;

        [Serializable]
        private class MetricsResponse
        {
            public InferenceInfo inference;
            public VectorStoreInfo vector_store;
            public List<ServiceProbe> services;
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

        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (panelsBuilder == null || panelsBuilder.RightDashboardsRoot == null) return;

            // Remove the temporary placeholder header if present
            Transform oldPlaceholder = panelsBuilder.RightDashboardsRoot.Find("PlaceholderDrawer");
            if (oldPlaceholder != null) Destroy(oldPlaceholder.gameObject);

            BuildRightDashboards(panelsBuilder.RightDashboardsRoot);
            StartCoroutine(PollMetricsLoop());
        }

        private void BuildRightDashboards(RectTransform parent)
        {
            // 1. Top-Left: Inference & GPU Engine
            panelsBuilder.CreateDrawerOnParent(parent, "InferenceTelemetryDrawer", "INFERENCE // LLAMA-CPP",
                new Vector2(0f, 1f), new Vector2(36f, -92f), new Vector2(460f, 300f), out RectTransform infBody);

            _inferenceBodyText = CreateBodyText(infBody, new Vector2(12f, 52f), new Vector2(-12f, -10f),
                "MODEL: POLLING...\nSTATE: CONNECTING\nSLOTS: 0 / 0\nKV CACHE: 0 / 0 TOKENS");

            _kvCacheSlider = CreateProgressBar(infBody, new Vector2(12f, 16f), new Vector2(-12f, 34f));

            // 2. Bottom-Left: Qdrant & Vector Memory
            panelsBuilder.CreateDrawerOnParent(parent, "MemoryTelemetryDrawer", "MEMORY // QDRANT VECTORS",
                new Vector2(0f, 0f), new Vector2(36f, 96f), new Vector2(460f, 340f), out RectTransform memBody);

            _memoryBodyText = CreateBodyText(memBody, new Vector2(12f, 12f), new Vector2(-12f, -10f),
                "QDRANT STATUS: POLLING...\nCOLLECTIONS: 0\nTOTAL VECTORS: 0");

            // 3. Top-Right: Docker Mesh Container Matrix
            panelsBuilder.CreateDrawerOnParent(parent, "MeshMatrixDrawer", "MESH // SERVICE HEALTH",
                new Vector2(1f, 1f), new Vector2(-36f, -92f), new Vector2(480f, 360f), out RectTransform meshBody);

            _meshMatrixText = CreateBodyText(meshBody, new Vector2(12f, 12f), new Vector2(-12f, -10f),
                "PROBING AI-PLATFORM-MESH CONTAINERS...");

            // 4. Bottom-Right: Quick Sector Navigation
            panelsBuilder.CreateDrawerOnParent(parent, "SectorNavDrawer", "ROOM // SECTOR JUMP",
                new Vector2(1f, 0f), new Vector2(-36f, 96f), new Vector2(480f, 220f), out RectTransform navBody);

            var btnCore = panelsBuilder.CreateButton(navBody, "JumpCoreBtn", "[01] CORE INTERFACE (0°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -14f), new Vector2(440f, 36f));
            btnCore.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnCore.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.FrontCore); });

            var btnAdmin = panelsBuilder.CreateButton(navBody, "JumpAdminBtn", "[04] ADMIN CONSOLE (-90°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -60f), new Vector2(440f, 36f));
            btnAdmin.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnAdmin.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.LeftAdmin); });

            var btnRear = panelsBuilder.CreateButton(navBody, "JumpRearBtn", "[03] AUXILIARY BAY (180°)",
                new Vector2(0.5f, 1f), new Vector2(0f, -106f), new Vector2(440f, 36f));
            btnRear.GetComponent<RectTransform>().pivot = new Vector2(0.5f, 1f);
            btnRear.onClick.AddListener(() => { if (roomNavigator != null) roomNavigator.GoToStation(AriaRoomNavigator.RoomStation.RearReserve); });
        }

        private IEnumerator PollMetricsLoop()
        {
            while (true)
            {
                // Only poll actively when the user is looking at or turning toward the Right Dashboard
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
                                ApplyMetricsToUI(data);
                            }
                            catch (Exception ex)
                            {
                                Debug.LogWarning($"[ARIA Metrics] Parse error: {ex.Message}");
                            }
                        }
                        else
                        {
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
                    $"<b>STATE:</b> <color={stateColor}>{data.inference.state}</color>\n" +
                    $"<b>ACTIVE SLOTS:</b> {data.inference.slots_active} / {data.inference.slots_total}\n" +
                    $"<b>KV CACHE:</b> {data.inference.kv_tokens:N0} / {data.inference.kv_max:N0} tok ({kvRatio * 100f:F1}%)";

                if (_kvCacheSlider != null) _kvCacheSlider.value = kvRatio;
            }

            if (data.vector_store != null && _memoryBodyText != null)
            {
                string qColor = data.vector_store.online ? "#7CFF8A" : "#FF6B4A";
                string breakdown = (data.vector_store.details != null && data.vector_store.details.Count > 0)
                    ? "\n\n<b>COLLECTIONS:</b>\n• " + string.Join("\n• ", data.vector_store.details)
                    : "\n\n<i>No active collections reported.</i>";

                _memoryBodyText.text =
                    $"<b>QDRANT:</b> <color={qColor}>{(data.vector_store.online ? "ONLINE" : "OFFLINE")}</color>\n" +
                    $"<b>COLLECTIONS:</b> {data.vector_store.collections}\n" +
                    $"<b>TOTAL VECTORS:</b> {data.vector_store.total_points:N0}" +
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
                    lines.Add($"<b>{svc.name}</b>\n   {badge}");
                }
                _meshMatrixText.text = string.Join("\n", lines);
            }
        }

        private TextMeshProUGUI CreateBodyText(Transform parent, Vector2 offsetMin, Vector2 offsetMax, string initialText)
        {
            var go = new GameObject("DashboardText", typeof(RectTransform), typeof(TextMeshProUGUI));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            rt.offsetMin = offsetMin;
            rt.offsetMax = offsetMax;

            var tmp = go.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = 13f;
            tmp.color = TextWarm;
            tmp.richText = true;
            tmp.textWrappingMode = TextWrappingModes.Normal;
            tmp.text = initialText;
            return tmp;
        }

        private Slider CreateProgressBar(Transform parent, Vector2 offsetMin, Vector2 offsetMax)
        {
            var bgGo = new GameObject("KvBarBg", typeof(RectTransform), typeof(Image), typeof(Slider));
            bgGo.transform.SetParent(parent, false);
            var bgRt = bgGo.GetComponent<RectTransform>();
            bgRt.anchorMin = new Vector2(0f, 0f);
            bgRt.anchorMax = new Vector2(1f, 0f);
            bgRt.offsetMin = offsetMin;
            bgRt.offsetMax = offsetMax;
            bgGo.GetComponent<Image>().color = new Color32(10, 7, 4, 255);

            var fillArea = new GameObject("FillArea", typeof(RectTransform));
            fillArea.transform.SetParent(bgGo.transform, false);
            var faRt = fillArea.GetComponent<RectTransform>();
            faRt.anchorMin = Vector2.zero;
            faRt.anchorMax = Vector2.one;
            faRt.offsetMin = new Vector2(2f, 2f);
            faRt.offsetMax = new Vector2(-2f, -2f);

            var fillGo = new GameObject("Fill", typeof(RectTransform), typeof(Image));
            fillGo.transform.SetParent(fillArea.transform, false);
            var fillRt = fillGo.GetComponent<RectTransform>();
            fillRt.anchorMin = Vector2.zero;
            fillRt.anchorMax = Vector2.one;
            fillRt.offsetMin = Vector2.zero;
            fillRt.offsetMax = Vector2.zero;
            fillGo.GetComponent<Image>().color = GoldPrimary;

            var slider = bgGo.GetComponent<Slider>();
            slider.interactable = false;
            slider.transition = Selectable.Transition.None;
            slider.fillRect = fillRt;
            slider.value = 0f;
            return slider;
        }
    }
}
