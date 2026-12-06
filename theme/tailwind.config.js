/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["../templates/**/*.html", "../apps/**/*.py", "../apps/**/templates/**/*.html"],
  theme: {
    extend: {
      colors: {
        brand: {
          50: "#eef4ff",
          100: "#dbe6fe",
          200: "#bfd3fe",
          300: "#93b4fd",
          400: "#608bfa",
          500: "#3b65f6",
          600: "#2546eb",
          700: "#1d35d8",
          800: "#1e2daf",
          900: "#1e2c8a",
          950: "#171d54",
        },
      },
      fontFamily: {
        sans: ["'Plus Jakarta Sans'", "Inter", "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ["'JetBrains Mono'", "ui-monospace", "SFMono-Regular", "monospace"],
      },
      boxShadow: {
        soft: "0 1px 2px 0 rgba(15, 23, 42, 0.04), 0 4px 16px -2px rgba(15, 23, 42, 0.06)",
        glow: "0 0 0 1px rgba(37, 70, 235, 0.12), 0 12px 32px -8px rgba(37, 70, 235, 0.22)",
      },
    },
  },
  plugins: [require("@tailwindcss/forms"), require("@tailwindcss/typography")],
};
