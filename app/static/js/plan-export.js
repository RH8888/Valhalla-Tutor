/* Valhalla Tutor — Pass Active Light/Dark Mode to Dedicated DB Sheet Export Links */
(function () {
    "use strict";

    document.addEventListener("DOMContentLoaded", function () {
        document.querySelectorAll("[data-plan-export-link]").forEach(function (link) {
            link.addEventListener("click", function () {
                var baseUrl = link.getAttribute("data-base-url");
                var fmt = link.getAttribute("data-plan-export-link") || "sheet";
                if (!baseUrl) return;
                var activeMode = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
                link.setAttribute("href", baseUrl + "?format=" + encodeURIComponent(fmt) + "&mode=" + encodeURIComponent(activeMode));
            });
        });
    });
})();
