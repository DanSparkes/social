/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./src/templates/**/*.html",
    "./src/**/templates/**/*.html",
  ],
  safelist: [
    {
      pattern: /^ql-/,
    },
  ],
  theme: {
    borderRadius: {
      none: '0',
      sm: 'var(--radius)',
      DEFAULT: 'var(--radius)',
      md: 'var(--radius)',
      lg: 'var(--radius)',
      xl: 'var(--radius)',
      '2xl': 'var(--radius)',
      full: '9999px',
    },
    extend: {
      colors: {
        nex: {
          primary: 'rgb(var(--nex-primary) / <alpha-value>)',
          secondary: 'rgb(var(--nex-secondary) / <alpha-value>)',
          accent: 'rgb(var(--nex-accent) / <alpha-value>)',
          dark: 'rgb(var(--nex-dark) / <alpha-value>)',
          card: 'rgb(var(--nex-card) / <alpha-value>)',
          muted: 'rgb(var(--nex-muted) / <alpha-value>)',
          surface: 'rgb(var(--nex-surface) / <alpha-value>)',
          border: 'rgb(var(--nex-border) / <alpha-value>)',
        }
      },
      fontFamily: {
        sans: ['Verdana', 'Tahoma', '"Trebuchet MS"', 'system-ui', 'sans-serif'],
        display: ['"Trebuchet MS"', 'Verdana', 'Tahoma', 'sans-serif'],
      },
      boxShadow: {
        hard: '2px 2px 0 rgb(var(--nex-shadow) / 0.35)',
        'hard-sm': '1px 1px 0 rgb(var(--nex-shadow) / 0.35)',
      },
    },
  },
  plugins: [],
};
