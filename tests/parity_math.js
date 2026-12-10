const DIST_LENGTH = 355;
function calculateDistribution(numbers) {
            const counts = new Array(355).fill(0);
            numbers.forEach(num => { if (num >= 1 && num <= 355) counts[num - 1]++; });
            const total = numbers.length;
            return counts.map(c => c / total);
        }

        function calculateStats(numbers) {
            const sorted = [...numbers].sort((a, b) => a - b);
            const mean = numbers.reduce((a, b) => a + b, 0) / numbers.length;
            const variance = numbers.reduce((sum, x) => sum + Math.pow(x - mean, 2), 0) / numbers.length;
            const freq = {};
            numbers.forEach(n => { freq[n] = (freq[n] || 0) + 1; });
            let modeVal = numbers[0], modeCount = 0;
            for (const [k, v] of Object.entries(freq)) {
                if (v > modeCount) { modeCount = v; modeVal = parseInt(k); }
            }
            return {
                mean, median: sorted[Math.floor(sorted.length / 2)],
                stdDev: Math.sqrt(variance), min: sorted[0],
                max: sorted[sorted.length - 1], unique: new Set(numbers).size,
                mode: modeVal, modeCount
            };
        }

        function calculateSimilarity(dist1, dist2, stats1, stats2) {
            if (!Array.isArray(dist1) || !Array.isArray(dist2) ||
                dist1.length !== DIST_LENGTH || dist2.length !== DIST_LENGTH) {
                return { cosineSimilarity: 0, jsDivergence: Infinity, modeScore: 0, overallScore: 0 };
            }
            const sum1 = dist1.reduce((sum, value) => sum + value, 0);
            const sum2 = dist2.reduce((sum, value) => sum + value, 0);
            if (sum1 <= 0 || sum2 <= 0) {
                return { cosineSimilarity: 0, jsDivergence: Infinity, modeScore: 0, overallScore: 0 };
            }

            let dotProduct = 0, norm1 = 0, norm2 = 0;
            let jsDiv = 0;
            const epsilon = 1e-12;
            for (let i = 0; i < DIST_LENGTH; i++) {
                const p = dist1[i] / sum1;
                const q = dist2[i] / sum2;
                dotProduct += p * q;
                norm1 += p * p;
                norm2 += q * q;
                const m = (p + q) / 2;
                if (p > 0) jsDiv += 0.5 * p * Math.log((p + epsilon) / (m + epsilon));
                if (q > 0) jsDiv += 0.5 * q * Math.log((q + epsilon) / (m + epsilon));
            }
            const cosineSim = dotProduct / (Math.sqrt(norm1) * Math.sqrt(norm2));

            const distribScore = cosineSim * Math.exp(-jsDiv);
            let modeScore = 0;
            if (stats1 && stats2) {
                const mode1 = stats1.mode, mode2 = stats2.mode;
                if (mode1 === mode2) {
                    modeScore = 1.0;
                } else {
                    const diff = Math.abs(mode1 - mode2);
                    modeScore = Math.max(0, 1 - diff / 50);
                }
            }
            const overallScore = modeScore * 0.5 + distribScore * 0.5;
            return { cosineSimilarity: cosineSim, jsDivergence: jsDiv, modeScore, overallScore };
        }

        function matchBaselines(testDistribution, testResults) {
            const testStats = calculateStats(testResults);
            return baselines.map(baseline => {
                const similarity = calculateSimilarity(testDistribution, baseline.distribution, testStats, baseline.stats);
                const modeMatch = testStats.mode === baseline.stats.mode;
                return { baseline, similarity, testStats, score: similarity.overallScore, modeMatch };
            }).sort((a, b) => b.score - a.score);
        }

        /* 与页面展示的百分比保持一致，避免结论与数字互相矛盾 */
        function scoreToPct(score) {
            return Number((score * 100).toFixed(2));
        }

        /* 综合匹配度 → 模型纯度结论 */
        function getPurityVerdict(score) {
            const pct = scoreToPct(score);
            if (pct >= 96) return { text: '模型一致', className: 'verdict-good' };
            if (pct >= 92) return { text: '模型有少许降智', className: 'verdict-warn' };
            return { text: '模型严重降智或者被偷换为其他模型', className: 'verdict-bad' };
        }

        /* 其他官方基准须比所选模型高出至少这么多个百分点，才判为可能被替换 */
        const REPLACE_MARGIN_PCT = 0.5;

        /* 两个匹配度按展示值相减，单位为百分点；按 0.01 取整，避免浮点误差影响边界判断 */
        function scoreGapPct(a, b) {
            return Math.round((scoreToPct(a) - scoreToPct(b)) * 100) / 100;
        }

        /* 一键鉴别结论：其他官方基准比所选模型高出 REPLACE_MARGIN_PCT 个百分点及以上，判为可能被替换 */
        function getQuickVerdict(claimedScore, bestOtherScore) {
            if (bestOtherScore != null && scoreGapPct(bestOtherScore, claimedScore) >= REPLACE_MARGIN_PCT) {
                return { text: '模型可能被替换', className: 'verdict-bad', replaced: true };
            }
            return getPurityVerdict(claimedScore);
        }


function mulberry(seed){let a=seed>>>0;return function(){a|=0;a=a+0x6D2B79F5|0;let t=Math.imul(a^a>>>15,1|a);t=t+Math.imul(t^t>>>7,61|t)^t;return ((t^t>>>14)>>>0)/4294967296;};}
const rnd = mulberry(42);
const out = [];
for (let k = 0; k < 5; k++) {
  const n1 = 40 + Math.floor(rnd()*200), n2 = 40 + Math.floor(rnd()*200);
  const mk = (n) => Array.from({length: n}, () => 1 + Math.floor(rnd()*355));
  const a = mk(n1), b = mk(n2);
  const d1 = calculateDistribution(a), d2 = calculateDistribution(b);
  const s1 = calculateStats(a), s2 = calculateStats(b);
  out.push({sim: calculateSimilarity(d1, d2, s1, s2), s1, s2, a, b});
}
const same = [217,137,217,127,247,217,187,177,147,127];
const ds = calculateDistribution(same), ss = calculateStats(same);
out.push({sim: calculateSimilarity(ds, ds, ss, ss), s1: ss, s2: ss});
console.log(JSON.stringify(out));
