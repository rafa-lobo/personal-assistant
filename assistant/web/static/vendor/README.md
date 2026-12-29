Vendored front-end assets (no build step).

- alpine.min.js: Alpine.js 3.17.6, MIT (https://github.com/alpinejs/alpine)
- htmx.min.js: htmx 2.0.11, MIT (https://github.com/bigskysoftware/htmx)
- ../icons/ui.svg: one `<symbol>` per icon, shapes only. All from Lucide 0.460.0, ISC,
  except `card-filled`, `cat-exclamation` and `cat-house`, drawn for this app (MIT),
  see LUCIDE-LICENSE.txt (https://github.com/lucide-icons/lucide)

The `cat-*` symbols mark task categories at 14 px inside a filled circle, so they are
heavier or filled.

To add an icon, copy only its shape elements into a new symbol with the same attributes.
A test fails on a symbol nothing uses: remove it with its last use.
