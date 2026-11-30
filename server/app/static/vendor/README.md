# Mitgelieferte Bibliotheken

Liegen im Repository, damit Formeln und Diagramme ohne Internet bzw. ohne CDN funktionieren.

| Bibliothek | Version | Dateien | Lizenz |
|---|---|---|---|
| KaTeX | 0.16.11 | `katex.min.js`, `katex.min.css`, Schriften (nur `.woff2`) | MIT |
| Mermaid | 11.4.1 | `mermaid.min.js` | MIT |
| Cytoscape.js | 3.30.2 | `cytoscape.min.js` (Concept Map) | MIT |

Aktualisieren: `npm pack katex@<version> mermaid@<version>`, Dateien aus `package/dist/` hierher kopieren
und die Versionen oben sowie in den Templates anpassen.
