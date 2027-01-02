"""Executable browser policy applied before crawler HTML extraction.

安全与性能设计：
- 弹层/隐私框移除采用定点选择器 + 先读后写两阶段批处理（杜绝遍历 `body *` 引发重排抖动与误删正文）。
- iframe 与 shadow DOM 内容在 Python 侧只读收集并返回 ``extra_html`` 字符串，
  绝不向主文档 DOM 回灌 ``innerHTML``（消除二次脚本执行与 DOM 污染）。
"""

from __future__ import annotations

import logging

from magnet_harvester.config import CrawlerConfig

log = logging.getLogger(__name__)


class DynamicPagePolicy:
    """Prepare a browser page through one idempotent, non-DOM-injecting interface."""

    def __init__(self, config: CrawlerConfig):
        self._config = config

    async def prepare(self, page) -> str:
        if self._config.remove_overlay_elements or self._config.remove_consent_popups:
            await page.evaluate(
                r"""
                ({ removeOverlays, removeConsent }) => {
                    // 定点候选选择器：仅扫描弹层/对话框/固定遮罩候选，绝不遍历整个 body *
                    const candidates = document.querySelectorAll(
                        "dialog,[aria-modal='true'],[role='dialog'],[class*='modal' i],[class*='overlay' i],[class*='popup' i],[class*='cookie' i],[class*='consent' i],[id*='modal' i],[id*='overlay' i],[id*='cookie' i],[id*='consent' i]"
                    );
                    const vw = window.innerWidth || 1;
                    const vh = window.innerHeight || 1;
                    // 第一阶段：只读测量（避免读写交替触发强制同步布局抖动）
                    const toRemove = [];
                    for (const el of candidates) {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const text = (el.innerText || "").toLowerCase();
                        const looksModal = el.matches("dialog,[aria-modal='true'],[role='dialog']");
                        const isFloating = style.position === "fixed" || style.position === "sticky";
                        const blocksPage =
                            isFloating &&
                            rect.width * rect.height > vw * vh * 0.25 &&
                            Number(style.zIndex || 0) >= 10;
                        const looksConsent =
                            /cookie|consent|privacy|同意|隐私|接受|accept|agree/.test(text);
                        const shouldRemove =
                            (removeOverlays && blocksPage) ||
                            (removeConsent && (looksModal || isFloating) && looksConsent);
                        if (!shouldRemove) {
                            continue;
                        }
                        if (
                            (el.querySelector && el.querySelector("a[href*='magnet:' i]")) ||
                            /magnet:\?|magnet%3a%3f|magnet\s*&#0*(?:58|x3a);|magnet:\s*&#0*(?:63|x3f);|bWFnbmV0/i.test(
                                el.innerHTML || ""
                            )
                        ) {
                            continue;
                        }
                        toRemove.push(el);
                    }
                    // 第二阶段：批量移除
                    for (const el of toRemove) {
                        el.remove();
                    }
                    if (document.documentElement) document.documentElement.style.overflow = "auto";
                    if (document.body) document.body.style.overflow = "auto";
                }
                """,
                {
                    "removeOverlays": self._config.remove_overlay_elements,
                    "removeConsent": self._config.remove_consent_popups,
                },
            )

        if self._config.scan_full_page:
            delay_ms = int(self._config.scroll_delay * 1000)
            for _ in range(max(0, self._config.max_scroll_steps)):
                reached_end = await page.evaluate(
                    "() => { const before = window.scrollY; window.scrollBy(0, window.innerHeight); "
                    "const h = document.documentElement ? document.documentElement.scrollHeight : 0; "
                    "return window.scrollY === before || (window.scrollY + window.innerHeight >= h); }"
                )
                if delay_ms > 0:
                    await page.wait_for_timeout(delay_ms)
                if reached_end is True:
                    break

        extra_chunks: list[str] = []

        # 在 Python 侧经 Playwright page.frames 只读提取子 frame HTML（绝不回灌主 DOM）
        if self._config.process_iframes:
            main_frame = getattr(page, "main_frame", None)
            for frame in getattr(page, "frames", ()) or ():
                if main_frame is not None and frame == main_frame:
                    continue
                try:
                    content = await frame.content()
                    if isinstance(content, str) and content:
                        extra_chunks.append(content)
                except Exception:
                    log.debug("读取 iframe 内容失败，跳过", exc_info=True)

        # 只读收集 Shadow DOM HTML 字符串数组回传 Python（绝不向主文档写入 innerHTML）
        if self._config.flatten_shadow_dom:
            try:
                shadow_chunks = await page.evaluate(
                    """
                    () => {
                        const out = [];
                        const stack = [...document.querySelectorAll("*")];
                        let visited = 0;
                        const MAX_NODES = 20000;
                        while (stack.length && visited < MAX_NODES) {
                            visited += 1;
                            const node = stack.pop();
                            if (node && node.shadowRoot) {
                                out.push(node.shadowRoot.innerHTML || "");
                                stack.push(...node.shadowRoot.querySelectorAll("*"));
                            }
                        }
                        return out;
                    }
                    """
                )
                if isinstance(shadow_chunks, list):
                    for chunk in shadow_chunks:
                        if isinstance(chunk, str) and chunk:
                            extra_chunks.append(chunk)
            except Exception:
                log.debug("读取 shadow DOM 内容失败，跳过", exc_info=True)

        # 去重保序，确保多次 prepare(page) 幂等
        unique_chunks = list(dict.fromkeys(extra_chunks))
        return "\n".join(unique_chunks)
