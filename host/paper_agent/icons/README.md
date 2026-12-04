# Bundled bitmap icons

`lucide_bitmaps.json` contains 94 downloadable Lucide icons rasterized into 32 × 32, one-bit PBM bitmaps. Each row is byte-packed, most-significant bit first, with `1` representing a black pixel. The editor scales these bitmaps with nearest-neighbour sampling so their edges stay crisp on the Wireless Paper display.

Source: [Lucide](https://github.com/lucide-icons/lucide), retrieved 2026-12-03. Both the Lucide ISC license and the Feather MIT license are included here because Lucide identifies a number of its icons as derived from Feather. The editor needs no internet connection to use the bundled icons.

The JSON manifest records the icon names, dimensions, format, source, and packed bitmap data. The UI can search the collection by name.
