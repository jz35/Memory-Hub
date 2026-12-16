// The icon and the wordmark share the same folded silhouette.
const base = 'V25Q31 30 26 30H22V21Q22 20 21 21L17.5 24.5L14 21Q13 20 13 21V30H9Q4 30 4 25Z';
const page = 'M4 25V9Q4 4 9 4H20V13Q20 15 22 15H31' + base + 'M22 4L31 13H26Z';

export function BrandMark() {
  return <span className="brand-mark" aria-hidden="true">
    <svg viewBox="0 0 35 34" fill="currentColor"><path d={page}/></svg>
  </span>;
}

export function Wordmark() {
  return <span className="wordmark" role="img" aria-label="Memory Hub">
    <svg viewBox="4 4 27 26" fill="currentColor" aria-hidden="true"><path d={page}/></svg>
    <span aria-hidden="true">emory</span>
    <svg className="hub-initial" viewBox="0 0 27 26" fill="currentColor" aria-hidden="true">
      {/* The gap between the two halves stays transparent in both themes. */}
      <path d="M0 21V17L2.3 13L0 9V5Q0 0 5 0H9V9H10.6L14.20 13L10.6 17H9V26H5Q0 26 0 21ZM12.80 9H18V0H22Q27 0 27 5V9L24.7 13L27 17V21Q27 26 22 26H18V17H12.80L16.40 13Z"/>
    </svg>
    <span aria-hidden="true">ub</span>
  </span>;
}
