/* Safe local KaTeX math renderer and editor toolbar helper for Academic Q&A */
(function () {
    "use strict";

    function renderMathSegments(text, container) {
        container.textContent = "";
        if (!text) return;

        // Tokenize escaped \$, display $$...$$, and inline $...$ safely without HTML injection.
        const pattern = /\\\$|\$\$([\s\S]+?)\$\$|\$([^\n$]+?)\$/g;
        let lastIndex = 0;
        let match;

        while ((match = pattern.exec(text)) !== null) {
            if (match.index > lastIndex) {
                container.appendChild(
                    document.createTextNode(text.slice(lastIndex, match.index))
                );
            }
            if (match[0] === "\\$") {
                container.appendChild(document.createTextNode("$"));
            } else if (match[1] !== undefined) {
                const expr = match[1].trim();
                const block = document.createElement("div");
                block.setAttribute("dir", "ltr");
                block.className = "qa-math-block my-2 overflow-x-auto text-center py-1";
                if (window.katex && typeof window.katex.render === "function") {
                    try {
                        window.katex.render(expr, block, {
                            displayMode: true,
                            throwOnError: false,
                            trust: false,
                            strict: "ignore",
                        });
                    } catch (_) {
                        block.textContent = "$$" + expr + "$$";
                    }
                } else {
                    block.textContent = "$$" + expr + "$$";
                }
                container.appendChild(block);
            } else if (match[2] !== undefined) {
                const expr = match[2].trim();
                const span = document.createElement("span");
                span.setAttribute("dir", "ltr");
                span.className = "qa-math-inline inline-block align-middle mx-0.5";
                if (window.katex && typeof window.katex.render === "function") {
                    try {
                        window.katex.render(expr, span, {
                            displayMode: false,
                            throwOnError: false,
                            trust: false,
                            strict: "ignore",
                        });
                    } catch (_) {
                        span.textContent = "$" + expr + "$";
                    }
                } else {
                    span.textContent = "$" + expr + "$";
                }
                container.appendChild(span);
            }
            lastIndex = pattern.lastIndex;
        }
        if (lastIndex < text.length) {
            container.appendChild(document.createTextNode(text.slice(lastIndex)));
        }
    }

    window.renderQaMath = function (root) {
        const scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll("[data-qa-math]").forEach((el) => {
            const raw = el.getAttribute("data-qa-raw");
            const sourceText = raw !== null ? raw : (el.textContent || "");
            if (raw === null) {
                el.setAttribute("data-qa-raw", sourceText);
            }
            renderMathSegments(sourceText, el);
        });
    };

    window.insertQaMathSnippet = function (textareaId, snippet) {
        const el = document.getElementById(textareaId);
        if (!el) return;
        const start = el.selectionStart || 0;
        const end = el.selectionEnd || 0;
        const val = el.value || "";
        el.value = val.slice(0, start) + snippet + val.slice(end);
        const cursor = start + snippet.length;
        el.focus();
        el.setSelectionRange(cursor, cursor);
        el.dispatchEvent(new Event("input", { bubbles: true }));
    };

    window.updateQaMathPreview = function (textareaId, previewId) {
        const ta = document.getElementById(textareaId);
        const prev = document.getElementById(previewId);
        if (!ta || !prev) return;
        const text = (ta.value || "").trim();
        if (!text) {
            prev.classList.add("hidden");
            prev.textContent = "";
            return;
        }
        prev.classList.remove("hidden");
        renderMathSegments(ta.value, prev);
    };

    document.addEventListener("DOMContentLoaded", () => window.renderQaMath(document));
    document.body.addEventListener("htmx:afterSwap", (evt) => {
        window.renderQaMath(evt.target || document);
    });
})();
