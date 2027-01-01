/** A sunset over the city: sun, skyline and palms. Drawn here, so nothing has to be loaded. Only decoration. */
const TOWERS = [[0, 70], [46, 118], [88, 90], [126, 160], [172, 104], [214, 138], [262, 76], [306, 186], [350, 122], [396, 92], [440, 150], [486, 108],
  [530, 204], [578, 134], [622, 84], [666, 166], [712, 116], [758, 146], [804, 78], [848, 192], [894, 126], [940, 98], [984, 156], [1030, 110], [1076, 172],
  [1122, 88], [1166, 132], [1212, 104], [1256, 148], [1302, 82], [1346, 120], [1392, 96]];
const FRONDS = [-172, -146, -118, -90, -62, -34, -8, 16, 164];

function Palm({ x, y, size, lean }: { x: number; y: number; size: number; lean: number }) {
  return (
    <g transform={`translate(${x} ${y}) scale(${size})`}>
      <path d={`M-9 0 C ${lean * 0.2 - 5} -90, ${lean * 0.5 - 5} -170, ${lean - 4} -240 L ${lean + 4} -240 C ${lean * 0.5 + 7} -170, ${lean * 0.2 + 8} -90, 10 0 Z`} />
      <g transform={`translate(${lean} -240)`}>
        {FRONDS.map((turn) => (
          <path key={turn} transform={`rotate(${turn}) scale(1 ${Math.abs(turn) > 90 ? -1 : 1})`}
            d="M0 0 C 26 -26, 74 -28, 112 20 L 98 12 L 97 27 L 84 7 L 79 24 L 69 2 L 62 19 L 54 -1 L 46 15 L 39 -2 L 30 10 L 24 -1 Z" />))}
      </g>
    </g>
  );
}

export function Scene() {
  return (
    <svg className="scene" viewBox="0 0 1440 700" preserveAspectRatio="xMidYMax slice" aria-hidden="true">
      <defs>
        <linearGradient id="sun" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#ffe14d" /><stop offset="1" stopColor="#ff5f6d" /></linearGradient>
      </defs>
      <circle cx="1000" cy="420" r="210" fill="url(#sun)" />
      <g fill="#a02bd0" opacity=".55">{TOWERS.map(([x, h]) => <rect key={x} x={x - 20} y={640 - h * 1.35} width="38" height={h * 1.35 + 60} />)}</g>
      <g fill="#5a1aa8">{TOWERS.map(([x, h]) => <rect key={x} x={x} y={640 - h * 0.8} width="44" height={h * 0.8 + 60} />)}</g>
      <g fill="#2b0d5c">
        <Palm x={1370} y={700} size={2.1} lean={-46} /><Palm x={1200} y={700} size={1.25} lean={30} />
        <Palm x={760} y={700} size={0.85} lean={-16} /><Palm x={60} y={700} size={1.05} lean={26} />
      </g>
    </svg>
  );
}

/** The name as on a postcard: slanted, with the sunset inside the letters. */
export function Wordmark() {
  return <span className="wordmark" role="img" aria-label="Golden Hour"><span data-text="Golden">Golden</span><span data-text="Hour">Hour</span></span>;
}
