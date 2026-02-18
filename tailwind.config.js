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
    extend: {
      colors: {
        nex: {
          primary: '#3b82f6',
          secondary: '#06b6d4',
          accent: '#0ea5e9',
          dark: '#0f172a',
          card: '#1e293b',
          muted: '#64748b',
          surface: '#334155'
        }
      },
      fontFamily: {
        sans: ['Inter', 'system-ui', 'sans-serif'],
      },
    },
  },
  plugins: [],
};
