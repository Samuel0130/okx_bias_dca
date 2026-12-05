/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./app/**/*.{ts,tsx}", "./components/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: "#0c0c0e",
        panel: "#161618",
        "panel-2": "#1e1e22",
        line: "#2a2a30",
        up: "#27c46a",
        down: "#e85d75",
        accent: "#27c46a",
        warn: "#e8b84a",
        danger: "#e85d75",
        muted: "#8d8d97",
        text: "#f4f4f6",
      },
      fontFamily: {
        sans: [
          "var(--font-sans)",
          "PingFang SC",
          "Microsoft YaHei",
          "system-ui",
          "sans-serif",
        ],
        mono: [
          "var(--font-sans)",
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Consolas",
          "monospace",
        ],
      },
      borderRadius: {
        card: "16px",
        pill: "999px",
      },
    },
  },
  plugins: [],
};
