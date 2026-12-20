/* Apply the stored theme and text size before paint to avoid a flash. */
(function () {
  var sizes = ["0.75", "0.85", "1", "1.15", "1.35"];
  var migrate = { "1": "1", "1.15": "1", "1.3": "1", "1.5": "1" };
  var theme = "dark";
  var scale = "1";
  try {
    var t = localStorage.getItem("openobd-theme");
    if (t !== "light" && t !== "dark") {
      t = (window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
    }
    theme = t;
    var saved = localStorage.getItem("openobd-text-scale");
    if (localStorage.getItem("openobd-text-scale-v") === "2") {
      scale = sizes.indexOf(saved) >= 0 ? saved : "1";
    } else {
      scale = Object.prototype.hasOwnProperty.call(migrate, saved) ? migrate[saved] : (sizes.indexOf(saved) >= 0 ? saved : "1");
      try { localStorage.setItem("openobd-text-scale", scale); localStorage.setItem("openobd-text-scale-v", "2"); } catch (e2) {}
    }
  } catch (e) {}
  document.documentElement.setAttribute("data-theme", theme);
  document.documentElement.style.setProperty("--scale", scale);
})();
