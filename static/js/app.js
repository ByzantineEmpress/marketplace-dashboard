/* ================================================================
   Marketplace Dashboard — JavaScript
   ================================================================

   Pure vanilla JS — no frameworks, no build tools.
   Handles:
   - Dashboard: load & display listings with filtering/pagination.
   - Admin: OAuth flow, manual sync, plugin list.
   - Flash messages: auto-dismiss after 4 seconds.

   ================================================================== */

/* --- Mobile navigation menu (hamburger) --- */
(function () {
    const navbar = document.getElementById("navbar");
    const burger = document.getElementById("nav-burger");
    const links = document.getElementById("nav-links");
    if (!navbar || !burger || !links) return;

    function setOpen(open) {
        navbar.classList.toggle("menu-open", open);
        burger.setAttribute("aria-expanded", open ? "true" : "false");
        burger.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    }

    burger.addEventListener("click", function (e) {
        e.stopPropagation();
        setOpen(!navbar.classList.contains("menu-open"));
    });

    // Close on any nav link (the browser follows the href afterwards).
    links.addEventListener("click", function (e) {
        if (e.target.closest("a")) {
            setOpen(false);
        }
    });

    // Close when tapping outside the navbar.
    document.addEventListener("click", function (e) {
        if (!navbar.contains(e.target)) {
            setOpen(false);
        }
    });

    // Close on Escape, for keyboard users.
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
            setOpen(false);
        }
    });
})();

/* --- Theme toggle (Dark / Light / Auto) --- */
(function () {
    const toggleBtn = document.getElementById("theme-toggle");
    const sunIcon = document.getElementById("theme-icon-sun");
    const moonIcon = document.getElementById("theme-icon-moon");

    function getPreferredTheme() {
        const stored = localStorage.getItem("theme");
        if (stored) return stored;
        return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }

    function applyTheme(theme) {
        if (theme === "dark") {
            document.documentElement.setAttribute("data-theme", "dark");
            if (sunIcon) sunIcon.style.display = "none";
            if (moonIcon) moonIcon.style.display = "block";
        } else {
            document.documentElement.setAttribute("data-theme", "light");
            if (sunIcon) sunIcon.style.display = "block";
            if (moonIcon) moonIcon.style.display = "none";
        }
    }

    const currentTheme = getPreferredTheme();
    applyTheme(currentTheme);

    if (toggleBtn) {
        toggleBtn.addEventListener("click", function () {
            const isDark = document.documentElement.getAttribute("data-theme") === "dark";
            const newTheme = isDark ? "light" : "dark";
            localStorage.setItem("theme", newTheme);
            applyTheme(newTheme);
        });
    }

    // Listen for system theme changes if user hasn't explicitly overridden
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function (e) {
        if (!localStorage.getItem("theme")) {
            applyTheme(e.matches ? "dark" : "light");
        }
    });
})();

/* --- Flash message auto-dismiss (shared by all pages) --- */
(function () {
    const flashes = document.querySelectorAll(".flash");
    flashes.forEach(function (el) {
        setTimeout(function () {
            el.style.transition = "opacity 0.4s";
            el.style.opacity = "0";
            setTimeout(function () { el.remove(); }, 400);
        }, 4000);
    });
})();

/* --- Sign out (button lives in the base nav, so this runs on every page) --- */
(function () {
    const btn = document.getElementById("signout-btn");
    if (!btn) return;
    btn.addEventListener("click", function () {
        btn.disabled = true;
        btn.textContent = "Signing out…";
        // The response deletes the session server-side and the auth
        // cookie; then we hop to the login page.
        fetch("/api/auth/logout", { method: "POST" })
            .catch(function () { /* network errors are fine — the cookie dies with the response */ })
            .finally(function () {
                location.href = "/login?logged_out=true";
            });
    });
})();

/* --- Shared helpers (used by dashboard.js and admin.js) --- */

/* Escape a string for safe insertion into HTML text OR quoted attributes (prevents XSS). */
function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

/* Validate that a dynamic URL is safe for href / src / location assignment. */
function isSafeUrl(url) {
    if (!url || typeof url !== "string") return false;
    var trimmed = url.trim();
    if (!trimmed) return false;
    if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return true;
    try {
        var parsed = new URL(trimmed, window.location.origin);
        return parsed.protocol === "https:" || parsed.protocol === "http:";
    } catch (_e) {
        return false;
    }
}
