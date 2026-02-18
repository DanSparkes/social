(function registerQuillEditor() {
  function ensureQuillAssets() {
    // Only load the JS; CSS is now handled by your Tailwind file
    if (!window.Quill && !document.getElementById('quill-cdn-js')) {
      const s = document.createElement('script');
      s.id = 'quill-cdn-js';
      s.src = 'https://cdn.jsdelivr.net/npm/quill@2.0.3/dist/quill.js';
      s.defer = true;
      document.head.appendChild(s);
    }
  }

  function quillEditorFactory() {
    return {
      quill: null,
      editorEl: null,
      contentEl: null,

      init() {
        ensureQuillAssets();
        this.editorEl = this.$refs.editor;
        this.contentEl = this.$refs.content;

        // Use nextTick to ensure the DOM is ready and visible
        // before Quill calculates positioning for the placeholder
        this.$nextTick(() => {
          this._setupQuill();
        });
      },

      _setupQuill() {
        if (!this.editorEl) return;

        // 1. Clear previous instances to prevent "ghost" placeholders
        this.editorEl.innerHTML = '';
        this.editorEl.className = '';

        // 2. Wait for the CDN script to actually be ready
        if (typeof Quill === 'undefined') {
          setTimeout(() => this._setupQuill(), 50);
          return;
        }

        // 3. Initialize Quill
        this.quill = new Quill(this.editorEl, {
          theme: 'snow',
          placeholder: 'Write your post...',
          modules: {
            toolbar: [
              ['bold', 'italic', 'underline', 'strike'],
              ['blockquote', 'code-block'],
              [{ list: 'ordered' }, { list: 'bullet' }],
              ['link'],
              ['clean']
            ]
          },
        });

        // 4. Sync initial content from the hidden input (if any)
        if (this.contentEl && this.contentEl.value) {
            this.quill.root.innerHTML = this.contentEl.value;
        }

        this._attachQuillListener();
      },

      _attachQuillListener() {
        if (!this.quill || !this.contentEl) return;

        // Use a simple anonymous function to keep the input synced
        this.quill.on('text-change', () => {
          this.contentEl.value = this.quill.root.innerHTML;
        });
      },

      syncContent() {
        if (this.quill && this.contentEl) {
          this.contentEl.value = this.quill.root.innerHTML;
        }
      },

      reset() {
        if (this.quill) this.quill.root.innerHTML = '';
        if (this.contentEl) this.contentEl.value = '';
      },

      destroy() {
        if (this.quill) {
          this.quill = null;
        }
        // Wipe the DOM element so it's fresh for the next Alpine init
        if (this.editorEl) {
          this.editorEl.innerHTML = '';
          this.editorEl.className = '';
        }
      }
    };
  }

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
