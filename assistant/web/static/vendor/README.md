Vendored front-end assets (no build step).

- alpine.min.js: Alpine.js 3.17.6, MIT (https://github.com/alpinejs/alpine)
- htmx.min.js: htmx 2.0.11, MIT (https://github.com/bigskysoftware/htmx)
- ../icons/ui.svg: one `<symbol>` per icon, shapes only. All from Lucide 0.460.0, ISC,
  except `card-filled` and `cat-exclamation`, drawn for this app (MIT),
  see LUCIDE-LICENSE.txt (https://github.com/lucide-icons/lucide)

The `cat-*` symbols mark task categories at 14 px inside a hollow circle: outlines only,
with a slightly heavier stroke than the others so they read at that size.

To add an icon, copy only its shape elements into a new symbol with the same attributes.
A test fails on a symbol nothing uses: remove it with its last use.
