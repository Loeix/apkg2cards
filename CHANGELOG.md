# Journal des modifications

## 0.7.0-beta.1

- Lecture du format d'export récent d'Anki (`.anki21b`) : plus besoin de cocher « Prendre en
  charge les anciennes versions d'Anki ».
- Nouvelle dépendance : `zstandard`.

## 0.6.0-beta.1

- Les images des propositions et des explications de QCM sont imprimées.
- Japonais, chinois, coréen, thaï, emojis et symboles : police de secours automatique.
- Avertissements après la conversion : images absentes ou non gérées, caractères sans police,
  formules LaTeX/MathJax, écritures non gérées (arabe, hébreu, écritures indiennes).
- Une image absente est remplacée par `[image]` au lieu de disparaître.
- Trous imbriqués et trous à plusieurs numéros (`{{c1,2::…}}`) correctement affichés.
- PDF de sortie ouvert dans un lecteur ou dossier absent : message clair, avant la conversion
  quand c'est possible.
- Les tests de l'interface tournent dans la CI, aussi sous Windows ; l'installateur n'est
  construit que si les tests passent.
