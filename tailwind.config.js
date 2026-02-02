/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './nexopia/templates/**/*.html',
    './nexopia/static/js/**/*.js',
  ],
  theme: {
    extend: {
      colors: {
        'nex-primary': '#3b82f6',
        'nex-secondary': '#06b6d4',
        'nex-accent': '#0ea5e9',
        'nex-dark': '#0f172a',
        'nex-card': '#1e293b',
        'nex-muted': '#64748b',
        'nex-surface': '#334155',
      },
    },
  },
  plugins: [],
}
