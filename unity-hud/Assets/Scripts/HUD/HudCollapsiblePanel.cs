using System;
using System.Collections;
using TMPro;
using UnityEngine;
using UnityEngine.UI;

namespace ARIA.HUD
{
    [RequireComponent(typeof(RectTransform))]
    public class HudCollapsiblePanel : MonoBehaviour
    {
        [Header("Panel Settings")]
        public string panelTitle = "PANEL";
        public bool startMinimized = false;
        public float animationDuration = 0.18f;
        public Vector2 expandedSize = new Vector2(300f, 420f);
        public float collapsedHeight = 30f;

        [Header("References (Auto-wired if built via AriaHudPanelsBuilder)")]
        public RectTransform bodyContainer;
        public CanvasGroup bodyCanvasGroup;
        public TextMeshProUGUI toggleLabel;

        public event Action<float> OnHeightChanged;

        private RectTransform _rect;
        private LayoutElement _layoutElement;
        private Coroutine _animRoutine;
        public bool IsMinimized { get; private set; }
        public float CurrentHeight => _rect != null ? _rect.sizeDelta.y : (IsMinimized ? collapsedHeight : expandedSize.y);

        private void Awake()
        {
            _rect = GetComponent<RectTransform>();
            _layoutElement = GetComponent<LayoutElement>();
            SetMinimized(startMinimized, instant: true);
        }

        public void Toggle() => SetMinimized(!IsMinimized, instant: false);

        public void SetMinimized(bool minimize, bool instant = false)
        {
            IsMinimized = minimize;
            if (toggleLabel != null)
                toggleLabel.text = IsMinimized ? "[+]" : "[-]";

            Vector2 targetSize = new Vector2(
                expandedSize.x,
                IsMinimized ? collapsedHeight : expandedSize.y
            );

            if (_animRoutine != null) StopCoroutine(_animRoutine);

            if (instant || !gameObject.activeInHierarchy)
            {
                ApplyHeight(targetSize);
                if (bodyContainer != null) bodyContainer.gameObject.SetActive(!IsMinimized);
                if (bodyCanvasGroup != null) bodyCanvasGroup.alpha = IsMinimized ? 0f : 1f;
            }
            else
            {
                _animRoutine = StartCoroutine(AnimatePanel(targetSize, !IsMinimized));
            }
        }

        private void ApplyHeight(Vector2 size)
        {
            _rect.sizeDelta = size;
            if (_layoutElement != null)
            {
                _layoutElement.minHeight = size.y;
                _layoutElement.preferredHeight = size.y;
            }
            OnHeightChanged?.Invoke(size.y);
        }

        private IEnumerator AnimatePanel(Vector2 targetSize, bool showBody)
        {
            if (showBody && bodyContainer != null)
                bodyContainer.gameObject.SetActive(true);

            Vector2 startSize = _rect.sizeDelta;
            float startAlpha = bodyCanvasGroup != null ? bodyCanvasGroup.alpha : (showBody ? 0f : 1f);
            float endAlpha = showBody ? 1f : 0f;
            float elapsed = 0f;

            while (elapsed < animationDuration)
            {
                elapsed += Time.unscaledDeltaTime;
                float t = Mathf.SmoothStep(0f, 1f, elapsed / animationDuration);
                ApplyHeight(Vector2.Lerp(startSize, targetSize, t));
                if (bodyCanvasGroup != null)
                    bodyCanvasGroup.alpha = Mathf.Lerp(startAlpha, endAlpha, t);
                yield return null;
            }

            //_rect.sizeDelta = targetSize;
            if (bodyCanvasGroup != null) bodyCanvasGroup.alpha = endAlpha;
            if (!showBody && bodyContainer != null)
                bodyContainer.gameObject.SetActive(false);
        }
    }
}
