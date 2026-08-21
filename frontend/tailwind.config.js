/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./app/**/*.{ts,tsx}", "./components/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: "#0b0e11",
        panel: "#12161c",
        "panel-2": "#1b2028",
        line: "#2b3139",
        up: "#2ebd85",
        down: "#f6465d",
        accent: "#2ebd85",
        warn: "#fcd535",
        danger: "#f6465d",
        muted: "#848e9c",
        text: "#eaecef",
      },
      fontFamily: {
        sans: [
          "var(--font-plex-sans)",
          "Segoe UI",
          "PingFang SC",
          "Microsoft YaHei",
          "system-ui",
          "sans-serif",
        ],
        mono: [
          "var(--font-plex-mono)",
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Consolas",
          "monospace",
        ],
      },
      boxShadow: {
        none: "none",
      },
    },
  },
  plugins: [],
};
