using System;
using System.Collections.Generic;
using CrimsonUI;
using GwentVisuals;
using HarmonyLib;
using MelonLoader;
using UnityEngine;
using UnityEngine.UI;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// A choice on the match setup screen: a small plaque that opens a list over the picture. Everything is made of
    /// the game's own parts, the buttons under a deck in the deck list ("Edit deck") and the deck's name label.
    /// </summary>
    internal sealed class DropList
    {
        internal struct Group { internal string Title; internal List<string> Items; }

        private const float RowHeight = 40f, ColumnWidth = 214f, Gap = 6f, Margin = 30f, TitleHeight = 34f;
        private const int MostRows = 9;

        private readonly UIMatchSetupPanel _panel;
        private readonly string _name;
        private readonly Func<string> _caption;
        private readonly Func<List<Group>> _items;
        private readonly Action<int> _picked;       // counted through all groups
        private ButtonControl _button;
        private GameObject _list;
        private readonly List<ButtonControl> _entries = new List<ButtonControl>();

        internal DropList(UIMatchSetupPanel panel, string name, Vector2 position, float width,
            Func<string> caption, Func<List<Group>> items, Action<int> picked)
        {
            _panel = panel; _name = "gbai_" + name; _caption = caption; _items = items; _picked = picked;
            Remove(panel, name);
            _button = Plaque(Center(panel), _name, position, width, caption());
            _button.OnLeftClick.AddListener(new Action(delegate { if (_list == null) Open(); else Close(); }), false, 1000);
        }

        internal void Refresh() { SetText(_button, _caption()); }

        internal static Transform Center(UIMatchSetupPanel panel)
        {
            return ((CanvasGroup)AccessTools.Field(typeof(UIMatchSetupPanel), "m_CenterSectionCG").GetValue(panel)).transform;
        }

        // ---- the list --------------------------------------------------------------------

        private void Open()
        {
            List<Group> groups = _items();
            int columns = 0, rows = 1;
            foreach (Group group in groups)
            {
                columns += Columns(group);
                rows = Math.Max(rows, (group.Items.Count + Columns(group) - 1) / Columns(group));
            }
            bool titles = groups.Count > 1;
            float width = columns * ColumnWidth + (columns - 1) * Gap + 2 * Margin;
            float height = rows * RowHeight + (titles ? TitleHeight : 0f) + 2 * Margin;

            _list = new GameObject(_name + "_list", typeof(RectTransform));
            RectTransform area = (RectTransform)_list.transform;
            area.SetParent(Center(_panel), false);
            // a big list over the picture, a small one right above its button
            Vector2 button = ((RectTransform)_button.transform).anchoredPosition;
            area.anchoredPosition = columns > 1 ? new Vector2(0f, -20f) : new Vector2(button.x, button.y + (RowHeight + height) / 2 + 4f);
            area.sizeDelta = new Vector2(width, height);

            // everything around it closes the list
            ButtonControl around = Plaque(area, "around", Vector2.zero, 4000f, "");
            ((RectTransform)around.transform).sizeDelta = new Vector2(4000f, 4000f);
            foreach (Image image in around.GetComponentsInChildren<Image>(true)) image.color = new Color(0f, 0f, 0f, 0.001f);
            around.OnLeftClick.AddListener(new Action(Close), false, 1000);
            _entries.Add(around);

            GameObject back = new GameObject("back", typeof(RectTransform), typeof(Image));
            RectTransform backArea = (RectTransform)back.transform;
            backArea.SetParent(area, false);
            backArea.sizeDelta = area.sizeDelta;
            Image wood = back.GetComponent<Image>();
            foreach (Image image in _panel.DeckPicker.GetComponentsInChildren<Image>(true))
                if (image.sprite != null && image.sprite.name.StartsWith("woodpanel_small_bg")) { wood.sprite = image.sprite; wood.type = Image.Type.Sliced; break; }
            if (wood.sprite == null) wood.color = new Color(0.07f, 0.05f, 0.04f, 0.96f);

            float left = -width / 2 + Margin, top = height / 2 - Margin;
            int number = 0;
            foreach (Group group in groups)
            {
                int wide = Columns(group), high = (group.Items.Count + wide - 1) / wide;
                float span = wide * ColumnWidth + (wide - 1) * Gap;
                if (titles) Title(area, group.Title, new Vector2(left + span / 2, top - TitleHeight / 2 + 4f), span);
                for (int i = 0; i < group.Items.Count; i++, number++)
                {
                    int column = i / high, row = i % high, chosen = number;
                    Vector2 place = new Vector2(left + column * (ColumnWidth + Gap) + ColumnWidth / 2,
                        top - (titles ? TitleHeight : 0f) - row * RowHeight - RowHeight / 2);
                    ButtonControl entry = Plaque(area, "entry" + number, place, ColumnWidth, group.Items[i]);
                    entry.OnLeftClick.AddListener(new Action(delegate { Close(); _picked(chosen); Refresh(); }), false, 1000);
                    _entries.Add(entry);
                }
                left += span + Gap;
            }
        }

        private static int Columns(Group group) { return Math.Max(1, (group.Items.Count + MostRows - 1) / MostRows); }

        private void Close()
        {
            foreach (ButtonControl entry in _entries) _panel.RemoveChild(entry);
            _entries.Clear();
            if (_list != null) UnityEngine.Object.Destroy(_list);
            _list = null;
        }

        /// <summary>The screen is used again for other kinds of matches.</summary>
        internal static void Remove(UIMatchSetupPanel panel, string name)
        {
            foreach (string part in new string[] { "gbai_" + name, "gbai_" + name + "_list" })
            {
                Transform old = Center(panel).Find(part);
                if (old == null) continue;
                foreach (ButtonControl button in old.GetComponentsInChildren<ButtonControl>(true)) panel.RemoveChild(button);
                old.name += "_old";
                UnityEngine.Object.Destroy(old.gameObject);
            }
        }

        // ---- parts -----------------------------------------------------------------------

        private ButtonControl Plaque(Transform parent, string name, Vector2 position, float width, string text)
        {
            object pool = AccessTools.Field(typeof(UIDeckListContainer), "m_DeckButtonPool").GetValue(_panel.DeckPicker.DeckList);
            object deck = AccessTools.Field(typeof(DropdownLimitedPool), "m_Prefab").GetValue(pool);
            ButtonControl template = (ButtonControl)AccessTools.Field(typeof(DropdownContainer), "m_ListButtonTemplate").GetValue(deck);
            ButtonControl button = UnityEngine.Object.Instantiate(template);
            button.name = name;
            RectTransform area = (RectTransform)button.transform;
            area.SetParent(parent, false);
            area.anchorMin = area.anchorMax = area.pivot = new Vector2(0.5f, 0.5f);
            area.anchoredPosition = position;
            area.sizeDelta = new Vector2(width, RowHeight);
            button.gameObject.SetActive(true);
            SetText(button, text);
            _panel.AddChild(button);
            return button;
        }

        private static void SetText(ButtonControl button, string text)
        {
            button.GetComponent<LabelButtonView>().SetRawText(text);
        }

        private void Title(Transform parent, string text, Vector2 position, float width)
        {
            Label source = (Label)AccessTools.Field(typeof(UIMatchSetupPanel), "m_DeckNameLabel").GetValue(_panel);
            Label title = UnityEngine.Object.Instantiate(source);
            title.name = "title";
            ContentSizeFitter fitter = title.GetComponent<ContentSizeFitter>();
            if (fitter != null) UnityEngine.Object.Destroy(fitter);
            RectTransform area = (RectTransform)title.transform;
            area.SetParent(parent, false);
            area.anchorMin = area.anchorMax = area.pivot = new Vector2(0.5f, 0.5f);
            area.anchoredPosition = position;
            area.sizeDelta = new Vector2(width, TitleHeight);
            title.SetRawText(text);
            title.Text.alignment = TMPro.TextAlignmentOptions.Center;
        }
    }
}
