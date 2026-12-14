/** An icon for a file by media type (shared by every file chip). */
export function fileIcon(mediaType: string): string {
  if (mediaType === "application/pdf") return "📄";
  if (
    mediaType === "text/csv" ||
    mediaType === "application/vnd.ms-excel" ||
    mediaType.includes("spreadsheet")
  )
    return "📊";
  if (mediaType.includes("word") || mediaType === "application/msword") return "📝";
  if (mediaType === "text/html") return "🌐";
  if (mediaType === "text/markdown") return "🗒";
  if (mediaType.startsWith("image/")) return "🖼";
  if (mediaType.includes("zip") || mediaType.includes("tar") || mediaType.includes("gzip"))
    return "🗜";
  if (mediaType === "application/json" || mediaType.startsWith("text/")) return "📃";
  return "📎";
}
