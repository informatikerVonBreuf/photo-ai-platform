const ICONS = { date: "📅", place: "📍", person: "👤" };

/**
 * Shows how the query was understood: dates and places become filters on the
 * photos' capture metadata (EXIF date, GPS place), the rest is searched
 * visually. Rendered from the search diagnostics.
 */
export default function QueryChips({ understanding }) {
  const chips = (understanding?.chips || []).filter((chip) => ICONS[chip.kind]);
  if (!chips.length) return null;
  const matched = understanding.matched_photos;
  return (
    <div className="queryChips" aria-label="Filtres compris dans la requête">
      {chips.map((chip, index) => (
        <span className={`queryChip queryChip-${chip.kind}`} key={`${chip.kind}-${index}`}>
          <span aria-hidden="true">{ICONS[chip.kind]}</span> {chip.text}
        </span>
      ))}
      {Number.isInteger(matched) && (
        <span className="queryChipNote">
          {matched === 0
            ? "aucune photo ne correspond à ces critères"
            : `${matched} photo(s) correspondent à la date / au lieu`}
        </span>
      )}
    </div>
  );
}
