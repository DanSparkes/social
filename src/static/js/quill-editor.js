(function registerQuillEditor(){
  // Ensure Quill CSS/JS and theme overrides are available. This centralizes
  // asset loading so templates don't need to include the CDN directly.
  function ensureQuillAssets() {
    // CSS
    if (!document.getElementById('quill-cdn-css')) {
      const link = document.createElement('link');
      link.id = 'quill-cdn-css';
      link.rel = 'stylesheet';
      link.href = 'https://cdn.jsdelivr.net/npm/quill@2.0.3/dist/quill.snow.css';
      document.head.appendChild(link);
    }

    // JS (load only if not present)
    if (!window.Quill && !document.getElementById('quill-cdn-js')) {
      const s = document.createElement('script');
      s.id = 'quill-cdn-js';
      s.src = 'https://cdn.jsdelivr.net/npm/quill@2.0.3/dist/quill.js';
      s.defer = true;
      document.head.appendChild(s);
    }

    // Dark-theme overrides (inject once)
    if (!document.getElementById('quill-overrides')) {
      const style = document.createElement('style');
      style.id = 'quill-overrides';
      style.textContent = `
#editor .ql-editor { color: #e2e8f0; min-height: 120px; }
#editor .ql-editor.ql-blank::before { color: #64748b; font-style: normal; }
.ql-toolbar.ql-snow { border: none; border-bottom: 1px solid #334155; background: transparent; }
.ql-toolbar .ql-stroke { stroke: #94a3b8; }
.ql-toolbar .ql-fill { fill: #94a3b8; }
.ql-toolbar .ql-picker-label { color: #94a3b8; }
.ql-toolbar button:hover .ql-stroke, .ql-toolbar .ql-picker-label:hover { stroke: #e2e8f0; color: #e2e8f0; }
#editor.ql-container.ql-snow { border: none; }
      `;
      document.head.appendChild(style);
    }
  }

  // Do NOT call ensureQuillAssets() here — assets should only be injected
  // when the component is actually instantiated (lazy, no global side-effects).

  // Factory used both as a global function (so x-data="quillEditor()" always
  // evaluates even if Alpine hasn't registered yet) and as the Alpine.data
  // factory when Alpine initializes.
  function quillEditorFactory() {
    return {
      quill: null,
      editorEl: null,
      contentEl: null,

      init() {
        // Lazy-load assets only when the component actually initializes
        ensureQuillAssets();

        this.editorEl = this.$refs && this.$refs.editor ? this.$refs.editor : null;
        this.contentEl = this.$refs && this.$refs.content ? this.$refs.content : null;
        this._setupQuill();
      },

      _setupQuill() {
        if (!this.editorEl) return;
        let existing = null;
        if (window.Quill && typeof Quill.find === 'function') {
          try { existing = Quill.find(this.editorEl); } catch (e) { existing = null; }
        }

        if (existing) {
          this.quill = existing;
          this._attachQuillListener();
          this.editorEl.dataset.quillInit = '1';
          return;
        }

        if ((this.editorEl.classList.contains('ql-container') || this.editorEl.dataset.quillInit === '1') && !existing) {
          this.editorEl.dataset.quillInit = '0';
        }

        if (typeof Quill === 'undefined') {
          setTimeout(() => this._setupQuill(), 100);
          return;
        }

        this.quill = new Quill(this.editorEl, {
          theme: 'snow',
          placeholder: 'Write your post…',
          modules: { toolbar: [['bold','italic','underline','strike'], ['blockquote','code-block'], [{list:'ordered'},{list:'bullet'}], ['link'], ['clean']] },
        });

        this.editorEl.dataset.quillInit = '1';
        this._attachQuillListener();
      },

      _attachQuillListener() {
        if (!this.quill || !this.contentEl) return;
        if (this.__quillChangeHandler) {
          try { this.quill.off('text-change', this.__quillChangeHandler); } catch (e) { /* noop */ }
        }
        this.__quillChangeHandler = () => { try { this.contentEl.value = this.quill.root.innerHTML; } catch (e) { /* noop */ } };
        this.quill.on('text-change', this.__quillChangeHandler);
        try { this.contentEl.value = this.quill.root.innerHTML; } catch (e) { /* noop */ }
      },

      syncContent() { if (this.quill && this.contentEl) { this.contentEl.value = this.quill.root.innerHTML; } },
      reset() { try { if (this.$el && this.$el.reset) this.$el.reset(); } catch (e){} if (this.quill && this.quill.root) this.quill.root.innerHTML = ''; if (this.contentEl) this.contentEl.value = ''; },
      destroy() { try { if (this.quill) { if (this.__quillChangeHandler) { try { this.quill.off('text-change', this.__quillChangeHandler); } catch(e){} this.__quillChangeHandler = null; } this.quill = null; } if (this.editorEl) this.editorEl.dataset.quillInit = '0'; } catch (err) { console.error('quillEditor.destroy', err); } }
    };
  }

  // Expose global factory so `x-data="quillEditor()"` always references
  // the real factory. Overwrite any placeholder defined earlier.
  window.quillEditor = quillEditorFactory;

  const register = () => {
    if (window.Alpine && typeof window.Alpine.data === 'function') {
      window.Alpine.data('quillEditor', quillEditorFactory);
    }
  };

  if (window.Alpine) {
    register();
  } else {
    document.addEventListener('alpine:init', register);
  }
})();
