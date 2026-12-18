// Compile from the repository root with the standalone Tailwind 3.4.17 CLI.
// tailwindcss -c musai/web/ui_src/tailwind.config.js -i musai/web/ui_src/app.css -o musai/web/assets/ui/app.css --minify
// Resolve colors at paint time so appearance changes also reach swapped fragments.
const themeColor = token => ({ opacityValue } = {}) => opacityValue === undefined
  ? `var(--${token})`
  : `color-mix(in srgb, var(--${token}) calc(${opacityValue} * 100%), transparent)`;

module.exports = {
  content: { relative: true, files: ["../templates/**/*.html"] },
  // course_hub builds the font class in Jinja. Keep the script-created assistant
  // bubble utilities too, even if their JS moves out of the template later.
  safelist: ["font-mono", "font-sans", "text-[12px]", "max-w-[80%]", "px-3.5"],
  theme: {
    extend: {
      colors: {
        paper: themeColor("paper"),
        surface: themeColor("surface"),
        line: themeColor("line"),
        ink: { DEFAULT: themeColor("ink"), soft: themeColor("ink-soft") },
        muted: themeColor("muted"),
        danger: themeColor("danger"),
        clay: { DEFAULT: themeColor("brand"), 600: themeColor("brand-ink"), 700: themeColor("brand-ink") },
        sage: { DEFAULT: themeColor("success"), 600: themeColor("success") },
      },
      fontFamily: {
        sans: ["DM Sans", "ui-sans-serif", "system-ui", "sans-serif"],
        serif: ["Instrument Serif", "ui-serif", "Georgia", "serif"],
      },
    },
  },
};
