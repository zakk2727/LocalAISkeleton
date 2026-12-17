using System.Collections;
using TMPro;
using UnityEngine;
using UnityEngine.UI;

namespace ARIA.HUD
{
    [RequireComponent(typeof(RectTransform), typeof(Image))]
    public class HudDockableWindow : MonoBehaviour
    {
        [Header("Window Settings")]
        public string windowTitle = "WINDOW";
        public bool startExpanded = false;
        public float transitionDuration = 0.20f;

        [Header("Docked State (Left Edge)")]
        public Vector2 dockedAnchor = new Vector2(0f, 1f);
        public Vector2 dockedPosition = new Vector2(36f, -92f);
        public Vector2 dockedSize = new Vector2(240f, 32f);

        [Header("Expanded Window State")]
        public Vector2 expandedAnchor = new Vector2(0.5f, 0.5f);
        public Vector2 expandedPosition = new Vector2(0f, 10f);
        public Vector2 expandedSize = new Vector2(1080f, 660f);

        [Header("References (Auto-wired by Builder)")]
        public RectTransform bodyContainer;
        public CanvasGroup bodyCanvasGroup;
        public TextMeshProUGUI toggleLabel;

        private RectTransform _rect;
        private Image _bgImage;
        private Coroutine _animRoutine;
        public bool IsExpanded { get; private set; }

        private void Awake()
        {
            _rect = GetComponent<RectTransform>();
            _bgImage = GetComponent<Image>();
            SetExpanded(startExpanded, instant: true);
        }

        public void Toggle() => SetExpanded(!IsExpanded, instant: false);

        public void SetExpanded(bool expand, bool instant = false)
        {
            IsExpanded = expand;
            if (toggleLabel != null)
                toggleLabel.text = IsExpanded ? "[DOCK <<]" : "[OPEN]";

            if (IsExpanded)
                transform.SetAsLastSibling();

            if (_animRoutine != null) StopCoroutine(_animRoutine);

            if (instant || !gameObject.activeInHierarchy)
            {
                ApplyStateInstant(IsExpanded);
            }
            else
            {
                _animRoutine = StartCoroutine(AnimateWindow(IsExpanded));
            }
        }

        private void ApplyStateInstant(bool expand)
        {
            _rect.anchorMin = expand ? expandedAnchor : dockedAnchor;
            _rect.anchorMax = expand ? expandedAnchor : dockedAnchor;
            _rect.pivot = expand ? expandedAnchor : dockedAnchor;
            _rect.anchoredPosition = expand ? expandedPosition : dockedPosition;
            _rect.sizeDelta = expand ? expandedSize : dockedSize;

            if (_bgImage != null)
                _bgImage.color = expand ? AriaHudTheme.PanelBgSolid : AriaHudTheme.HeaderBg;

            if (bodyContainer != null)
                bodyContainer.gameObject.SetActive(expand);

            if (bodyCanvasGroup != null)
            {
                bodyCanvasGroup.alpha = expand ? 1f : 0f;
                bodyCanvasGroup.blocksRaycasts = expand;
                bodyCanvasGroup.interactable = expand;
            }
        }

        private IEnumerator AnimateWindow(bool expand)
        {
            if (expand && bodyContainer != null)
                bodyContainer.gameObject.SetActive(true);

            Vector2 startAnchor = _rect.anchorMin;
            Vector2 targetAnchor = expand ? expandedAnchor : dockedAnchor;

            Vector2 startPos = _rect.anchoredPosition;
            Vector2 targetPos = expand ? expandedPosition : dockedPosition;

            Vector2 startSize = _rect.sizeDelta;
            Vector2 targetSize = expand ? expandedSize : dockedSize;

            Color startColor = _bgImage != null ? _bgImage.color : (Color)AriaHudTheme.HeaderBg;
            Color targetColor = expand ? (Color)AriaHudTheme.PanelBgSolid : (Color)AriaHudTheme.HeaderBg;

            float startAlpha = bodyCanvasGroup != null ? bodyCanvasGroup.alpha : (expand ? 0f : 1f);
            float targetAlpha = expand ? 1f : 0f;

            float elapsed = 0f;
            while (elapsed < transitionDuration)
            {
                elapsed += Time.unscaledDeltaTime;
                float t = Mathf.SmoothStep(0f, 1f, elapsed / transitionDuration);

                Vector2 curAnchor = Vector2.Lerp(startAnchor, targetAnchor, t);
                _rect.anchorMin = curAnchor;
                _rect.anchorMax = curAnchor;
                _rect.pivot = curAnchor;
                _rect.anchoredPosition = Vector2.Lerp(startPos, targetPos, t);
                _rect.sizeDelta = Vector2.Lerp(startSize, targetSize, t);

                if (_bgImage != null)
                    _bgImage.color = Color.Lerp(startColor, targetColor, t);

                if (bodyCanvasGroup != null)
                    bodyCanvasGroup.alpha = Mathf.Lerp(startAlpha, targetAlpha, t);

                yield return null;
            }

            ApplyStateInstant(expand);
        }
    }
}
