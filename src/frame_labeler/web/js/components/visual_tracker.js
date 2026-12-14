/**
 * Real-time pixel-level visual bounding-box tracker for Playground video playback.
 *
 * Operates on downscaled grayscale luma buffers captured from the live <video>
 * element via an offscreen <canvas>:
 * 1. Estimates regional & global camera motion (drone pan/orbit) on a 4x3 grid
 *    using coarse-to-fine ZNCC with median outlier rejection.
 * 2. Tracks each anchored detection box frame-to-frame with tight center-weighted
 *    ZNCC template matching, local camera-motion + velocity prediction, and
 *    sub-pixel parabolic refinement.
 * 3. Drops lost/occluded/out-of-frame tracks immediately (no lingering ghost boxes)
 *    and re-anchors cleanly at every healthy model-sampled keyframe.
 */

const DEFAULT_MAX_WORK_WIDTH = 640;
const DEFAULT_MAX_TRACKED_BOXES = 200;
const MIN_PATCH_SIZE = 10;
const MAX_PATCH_SPAN_RATIO = 0.35;
const MAX_GRID_SAMPLES = 14;
const MIN_STEP_MS = 12;
const MIN_BG_VARIANCE = 36;
const MIN_OBJ_VARIANCE = 16;
const SCORE_KEEP_THRESHOLD = 0.52;
const SCORE_ANCHOR_FLOOR = 0.42;
const SCORE_ADAPT_THRESHOLD = 0.68;
const MAX_ANCHOR_MEAN_DIFF = 68;
const MIN_ANCHOR_STD_RATIO = 0.35;
const MAX_ANCHOR_STD_RATIO = 2.85;
const TEMPLATE_EMA_ALPHA = 0.14;
const VELOCITY_EMA_ALPHA = 0.45;
const MAX_HISTORY_SAMPLES = 240;
const HISTORY_MIN_STEP_MS = 75;

function toFiniteNumber(val) {
  if (val === null || val === undefined || typeof val === "boolean") {
    return null;
  }
  if (typeof val === "string" && val.trim() === "") {
    return null;
  }
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

function clamp(val, lo, hi) {
  return val < lo ? lo : val > hi ? hi : val;
}

function median(values) {
  if (!values.length) {
    return 0;
  }
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 === 1
    ? sorted[mid]
    : (sorted[mid - 1] + sorted[mid]) * 0.5;
}

/**
 * Convert an RGBA Uint8ClampedArray into an 8-bit grayscale luma buffer.
 */
export function rgbaToGrayscale(rgba, width, height, outBuf = null) {
  const n = width * height;
  const gray = outBuf && outBuf.length === n ? outBuf : new Uint8Array(n);
  for (let i = 0, p = 0; i < n; i += 1, p += 4) {
    gray[i] = (77 * rgba[p] + 150 * rgba[p + 1] + 29 * rgba[p + 2]) >> 8;
  }
  return gray;
}

/**
 * Build a compact sampling descriptor for a box centered at (cx, cy) with size (bw, bh).
 * Pixels strictly inside the object box carry weight 1.0; optional tight rim carries 0.35
 * so small vehicles lock onto the vehicle silhouette rather than uniform background asphalt.
 */
export function buildWeightedPatch(gray, workW, workH, cx, cy, bw, bh) {
  const padX = bw < 16 ? 2 : 0;
  const padY = bh < 16 ? 2 : 0;
  const maxSpanW = Math.max(MIN_PATCH_SIZE, Math.round(workW * MAX_PATCH_SPAN_RATIO));
  const maxSpanH = Math.max(MIN_PATCH_SIZE, Math.round(workH * MAX_PATCH_SPAN_RATIO));
  const pw = clamp(Math.round(bw + padX * 2), MIN_PATCH_SIZE, maxSpanW);
  const ph = clamp(Math.round(bh + padY * 2), MIN_PATCH_SIZE, maxSpanH);
  const halfW = pw * 0.5;
  const halfH = ph * 0.5;

  const cols = Math.min(pw, MAX_GRID_SAMPLES);
  const rows = Math.min(ph, MAX_GRID_SAMPLES);
  const count = cols * rows;
  const offsetsX = new Int16Array(count);
  const offsetsY = new Int16Array(count);
  const weights = new Float32Array(count);
  const values = new Float32Array(count);

  const innerHalfW = Math.max(2, bw * 0.52);
  const innerHalfH = Math.max(2, bh * 0.52);

  let idx = 0;
  let wSum = 0;
  let meanSum = 0;
  const baseX = Math.round(cx);
  const baseY = Math.round(cy);

  for (let r = 0; r < rows; r += 1) {
    const fy = rows === 1 ? 0 : (r / (rows - 1) - 0.5) * (ph - 1);
    const dy = Math.round(fy);
    const py = clamp(baseY + dy, 0, workH - 1);
    const rowOff = py * workW;
    const inY = Math.abs(fy) <= innerHalfH;
    for (let c = 0; c < cols; c += 1) {
      const fx = cols === 1 ? 0 : (c / (cols - 1) - 0.5) * (pw - 1);
      const dx = Math.round(fx);
      const px = clamp(baseX + dx, 0, workW - 1);
      const w = inY && Math.abs(fx) <= innerHalfW ? 1.0 : 0.35;
      const v = gray[rowOff + px];
      offsetsX[idx] = dx;
      offsetsY[idx] = dy;
      weights[idx] = w;
      values[idx] = v;
      wSum += w;
      meanSum += w * v;
      idx += 1;
    }
  }

  const invWSum = wSum > 0 ? 1 / wSum : 1;
  const mean = meanSum * invWSum;
  const zeroMean = new Float32Array(count);
  let energy = 0;
  for (let i = 0; i < count; i += 1) {
    const d = values[i] - mean;
    zeroMean[i] = d;
    energy += weights[i] * d * d;
  }
  const variance = energy * invWSum;

  return {
    halfW: Math.ceil(halfW),
    halfH: Math.ceil(halfH),
    count,
    offsetsX,
    offsetsY,
    weights,
    wSum,
    invWSum,
    values,
    zeroMean,
    mean,
    std: Math.sqrt(Math.max(0, variance)),
    energy,
    variance,
  };
}

function measureWeightedPatch(gray, workW, workH, candX, candY, patch) {
  if (!patch || patch.energy <= 1e-3) {
    return null;
  }
  const { count, offsetsX, offsetsY, weights, invWSum, zeroMean, energy } = patch;
  const cx = Math.round(candX);
  const cy = Math.round(candY);
  if (cx < 0 || cx >= workW || cy < 0 || cy >= workH) {
    return null;
  }

  let meanSum = 0;
  for (let i = 0; i < count; i += 1) {
    const px = clamp(cx + offsetsX[i], 0, workW - 1);
    const py = clamp(cy + offsetsY[i], 0, workH - 1);
    meanSum += weights[i] * gray[py * workW + px];
  }
  const mean = meanSum * invWSum;

  let dot = 0;
  let candEnergy = 0;
  for (let i = 0; i < count; i += 1) {
    const px = clamp(cx + offsetsX[i], 0, workW - 1);
    const py = clamp(cy + offsetsY[i], 0, workH - 1);
    const dc = gray[py * workW + px] - mean;
    const w = weights[i];
    dot += w * zeroMean[i] * dc;
    candEnergy += w * dc * dc;
  }

  const candVar = candEnergy * invWSum;
  if (candVar < MIN_OBJ_VARIANCE) {
    return null;
  }
  const denom = Math.sqrt(energy * candEnergy);
  if (denom <= 1e-6) {
    return null;
  }
  return {
    score: dot / denom,
    mean,
    std: Math.sqrt(candVar),
  };
}

/**
 * Evaluate weighted ZNCC between a template patch and candidate center (candX, candY).
 * Returns -1 when candidate is out of bounds or nearly flat/textureless.
 */
export function scoreWeightedZncc(gray, workW, workH, candX, candY, patch) {
  const m = measureWeightedPatch(gray, workW, workH, candX, candY, patch);
  return m ? m.score : -1;
}

function samplePatchValues(gray, workW, workH, candX, candY, patch) {
  const { count, offsetsX, offsetsY } = patch;
  const cx = Math.round(candX);
  const cy = Math.round(candY);
  const vals = new Float32Array(count);
  for (let i = 0; i < count; i += 1) {
    const px = clamp(cx + offsetsX[i], 0, workW - 1);
    const py = clamp(cy + offsetsY[i], 0, workH - 1);
    vals[i] = gray[py * workW + px];
  }
  return vals;
}

function blendPatchTemplate(patch, newVals, alpha) {
  const { count, weights, invWSum, values } = patch;
  const keep = 1 - alpha;
  let meanSum = 0;
  for (let i = 0; i < count; i += 1) {
    const v = values[i] * keep + newVals[i] * alpha;
    values[i] = v;
    meanSum += weights[i] * v;
  }
  const mean = meanSum * invWSum;
  let energy = 0;
  for (let i = 0; i < count; i += 1) {
    const d = values[i] - mean;
    patch.zeroMean[i] = d;
    energy += weights[i] * d * d;
  }
  patch.energy = energy;
  patch.variance = energy * invWSum;
}

function parabolicOffset(leftVal, centerVal, rightVal) {
  const denom = leftVal - 2 * centerVal + rightVal;
  if (denom >= -1e-6) {
    return 0;
  }
  return clamp(0.5 * (leftVal - rightVal) / denom, -0.5, 0.5);
}

/**
 * Estimate global + regional camera shift between prevGray and currGray using a 4x3
 * background patch grid with coarse-to-fine ZNCC and median outlier rejection.
 */
export function estimateCameraMotion(prevGray, currGray, workW, workH, searchRadius = 10) {
  const cols = 4;
  const rows = 3;
  const patchW = clamp(Math.round(workW * 0.055), 16, 32);
  const patchH = clamp(Math.round(workH * 0.075), 14, 24);
  const r = clamp(Math.round(searchRadius), 4, 24);
  const marginX = Math.ceil(patchW * 0.5) + r + 2;
  const marginY = Math.ceil(patchH * 0.5) + r + 2;

  if (workW <= marginX * 2 || workH <= marginY * 2) {
    return { globalDx: 0, globalDy: 0, anchors: [] };
  }

  const samples = [];
  for (let gy = 0; gy < rows; gy += 1) {
    const cy = Math.round(
      marginY + ((workH - 2 * marginY) * (gy + 0.5)) / rows
    );
    for (let gx = 0; gx < cols; gx += 1) {
      const cx = Math.round(
        marginX + ((workW - 2 * marginX) * (gx + 0.5)) / cols
      );
      const patch = buildWeightedPatch(prevGray, workW, workH, cx, cy, patchW, patchH);
      if (patch.variance < MIN_BG_VARIANCE) {
        continue;
      }

      let bestDx = 0;
      let bestDy = 0;
      let bestScore = -1;
      const step = r >= 6 ? 2 : 1;
      for (let dy = -r; dy <= r; dy += step) {
        for (let dx = -r; dx <= r; dx += step) {
          const sc = scoreWeightedZncc(currGray, workW, workH, cx + dx, cy + dy, patch);
          if (sc > bestScore) {
            bestScore = sc;
            bestDx = dx;
            bestDy = dy;
          }
        }
      }

      if (step > 1 && bestScore > 0.35) {
        const cDx = bestDx;
        const cDy = bestDy;
        for (let dy = cDy - 1; dy <= cDy + 1; dy += 1) {
          for (let dx = cDx - 1; dx <= cDx + 1; dx += 1) {
            if (dx < -r || dx > r || dy < -r || dy > r) {
              continue;
            }
            const sc = scoreWeightedZncc(currGray, workW, workH, cx + dx, cy + dy, patch);
            if (sc > bestScore) {
              bestScore = sc;
              bestDx = dx;
              bestDy = dy;
            }
          }
        }
      }

      if (bestScore >= 0.72) {
        const sL = scoreWeightedZncc(currGray, workW, workH, cx + bestDx - 1, cy + bestDy, patch);
        const sR = scoreWeightedZncc(currGray, workW, workH, cx + bestDx + 1, cy + bestDy, patch);
        const sU = scoreWeightedZncc(currGray, workW, workH, cx + bestDx, cy + bestDy - 1, patch);
        const sD = scoreWeightedZncc(currGray, workW, workH, cx + bestDx, cy + bestDy + 1, patch);
        const subDx = sL > 0 && sR > 0 ? parabolicOffset(sL, bestScore, sR) : 0;
        const subDy = sU > 0 && sD > 0 ? parabolicOffset(sU, bestScore, sD) : 0;
        samples.push({
          cx,
          cy,
          dx: bestDx + subDx,
          dy: bestDy + subDy,
          score: bestScore,
        });
      }
    }
  }

  if (!samples.length) {
    return { globalDx: 0, globalDy: 0, anchors: [] };
  }

  const globalDx = median(samples.map((s) => s.dx));
  const globalDy = median(samples.map((s) => s.dy));
  // Reject foreground-contaminated anchors that disagree strongly with global median
  const maxResidual = Math.max(3.0, r * 0.45);
  const inliers = samples.filter(
    (s) => Math.hypot(s.dx - globalDx, s.dy - globalDy) <= maxResidual
  );

  return {
    globalDx: inliers.length ? median(inliers.map((s) => s.dx)) : globalDx,
    globalDy: inliers.length ? median(inliers.map((s) => s.dy)) : globalDy,
    anchors: inliers,
  };
}

function queryLocalCameraShift(camMotion, cx, cy, workW, workH) {
  if (!camMotion || !camMotion.anchors || camMotion.anchors.length < 3) {
    return {
      dx: camMotion?.globalDx ?? 0,
      dy: camMotion?.globalDy ?? 0,
    };
  }
  const sigma2 = Math.pow(Math.hypot(workW, workH) * 0.28, 2);
  let wSum = 0;
  let dxSum = 0;
  let dySum = 0;
  for (const a of camMotion.anchors) {
    const d2 = (cx - a.cx) * (cx - a.cx) + (cy - a.cy) * (cy - a.cy);
    const w = Math.exp(-d2 / sigma2) * a.score;
    wSum += w;
    dxSum += w * a.dx;
    dySum += w * a.dy;
  }
  if (wSum <= 1e-6) {
    return { dx: camMotion.globalDx, dy: camMotion.globalDy };
  }
  return { dx: dxSum / wSum, dy: dySum / wSum };
}

function normalizeDetectionsForTracking(detections, maxCount = DEFAULT_MAX_TRACKED_BOXES) {
  if (!Array.isArray(detections)) {
    return [];
  }
  const valid = [];
  for (const det of detections) {
    if (!det) {
      continue;
    }
    if (det.suppressed_by !== null && det.suppressed_by !== undefined) {
      continue;
    }
    if (det.filtered_reason !== null && det.filtered_reason !== undefined) {
      continue;
    }
    const x = toFiniteNumber(det.x);
    const y = toFiniteNumber(det.y);
    const w = toFiniteNumber(det.w);
    const h = toFiniteNumber(det.h);
    if (x === null || y === null || w === null || h === null || w <= 0 || h <= 0) {
      continue;
    }
    valid.push({
      target_id: det.target_id ?? null,
      target_name: det.target_name ?? null,
      x,
      y,
      w,
      h,
      confidence: toFiniteNumber(det.confidence),
    });
  }
  if (valid.length <= maxCount) {
    return valid;
  }
  valid.sort((a, b) => {
    const ca = a.confidence ?? 0;
    const cb = b.confidence ?? 0;
    if (cb !== ca) {
      return cb - ca;
    }
    return b.w * b.h - a.w * a.h;
  });
  return valid.slice(0, maxCount);
}

/**
 * Pure pixel-buffer visual box tracker (testable in both browser and Node).
 */
export class VisualBoxTracker {
  constructor(options = {}) {
    this.maxWorkWidth = Math.max(160, Math.round(options.maxWorkWidth ?? DEFAULT_MAX_WORK_WIDTH));
    this.maxTrackedBoxes = Math.max(10, Math.round(options.maxTrackedBoxes ?? DEFAULT_MAX_TRACKED_BOXES));
    this.maxTrackHorizonMs = Math.max(500, Number(options.maxTrackHorizonMs ?? 4500));
    this.reset();
  }

  reset() {
    this.workW = 0;
    this.workH = 0;
    this.frameW = 0;
    this.frameH = 0;
    this.anchorKey = null;
    this.anchorFrameIndex = -1;
    this.anchorPtsMs = null;
    this.lastPtsMs = null;
    this.prevGray = null;
    this.tracks = [];
    this.history = [];
    this.lastCameraShift = { dx: 0, dy: 0 };
  }

  isAnchored() {
    return this.prevGray !== null && this.anchorPtsMs !== null;
  }

  /**
   * Seed/re-anchor all detections from a real model-sampled keyframe onto its grayscale frame.
   */
  anchorFromGray(gray, workW, workH, frameW, frameH, ptsMs, detections, meta = {}) {
    const safeFrameW = Math.max(1, Number(frameW || workW));
    const safeFrameH = Math.max(1, Number(frameH || workH));
    const sx = workW / safeFrameW;
    const sy = workH / safeFrameH;

    this.workW = workW;
    this.workH = workH;
    this.frameW = safeFrameW;
    this.frameH = safeFrameH;
    this.anchorKey = meta.anchorKey ?? null;
    this.anchorFrameIndex = Number.isInteger(meta.frameIndex) ? meta.frameIndex : -1;
    this.anchorPtsMs = Number(ptsMs);
    this.lastPtsMs = Number(ptsMs);
    this.prevGray = new Uint8Array(gray);
    this.lastCameraShift = { dx: 0, dy: 0 };

    const cleanDets = normalizeDetectionsForTracking(detections, this.maxTrackedBoxes);
    this.tracks = [];
    for (let i = 0; i < cleanDets.length; i += 1) {
      const det = cleanDets[i];
      const bw = det.w * sx;
      const bh = det.h * sy;
      const cx = (det.x + det.w * 0.5) * sx;
      const cy = (det.y + det.h * 0.5) * sy;
      const anchorPatch = buildWeightedPatch(this.prevGray, workW, workH, cx, cy, bw, bh);
      const prevPatch = buildWeightedPatch(this.prevGray, workW, workH, cx, cy, bw, bh);
      this.tracks.push({
        id: `vt_${this.anchorFrameIndex}_${i}`,
        target_id: det.target_id,
        target_name: det.target_name,
        confidence: det.confidence,
        w: det.w,
        h: det.h,
        bw,
        bh,
        cx,
        cy,
        relVx: 0,
        relVy: 0,
        anchorPatch,
        prevPatch,
        score: 1.0,
        missStreak: 0,
        opacity: 1.0,
        alive: true,
      });
    }

    const boxes = this.getCurrentBoxes(false);
    this._recordHistory(this.lastPtsMs, boxes, this.anchorFrameIndex, "sampled");
    return boxes;
  }

  /**
   * Advance all active tracks by one decoded grayscale video frame.
   */
  stepFromGray(currGray, workW, workH, currentMs) {
    if (!this.isAnchored() || workW !== this.workW || workH !== this.workH) {
      return [];
    }
    const dtMs = Number(currentMs) - this.lastPtsMs;
    if (dtMs < MIN_STEP_MS) {
      return this.getCurrentBoxes(true);
    }
    const elapsedFromAnchorMs = Number(currentMs) - this.anchorPtsMs;
    if (elapsedFromAnchorMs > this.maxTrackHorizonMs) {
      this.tracks = [];
      this.prevGray = new Uint8Array(currGray);
      this.lastPtsMs = Number(currentMs);
      return [];
    }

    const dtSec = dtMs / 1000;
    const camSearchR = clamp(Math.ceil(6 + dtSec * 45), 6, 22);
    const camMotion = estimateCameraMotion(
      this.prevGray,
      currGray,
      workW,
      workH,
      camSearchR
    );
    this.lastCameraShift = { dx: camMotion.globalDx, dy: camMotion.globalDy };

    const objSearchR = clamp(Math.ceil(6 + dtSec * 75), 6, 20);
    const maxRelMovePx = Math.max(14, dtSec * 240);

    const aliveTracks = [];
    for (const track of this.tracks) {
      if (!track.alive) {
        continue;
      }
      const localCam = queryLocalCameraShift(camMotion, track.cx, track.cy, workW, workH);
      const baseX = track.cx + localCam.dx;
      const baseY = track.cy + localCam.dy;
      const predX = baseX + track.relVx * dtSec * 0.85;
      const predY = baseY + track.relVy * dtSec * 0.85;

      // If predicted center already exited the visible frame, drop cleanly.
      if (
        predX < -track.bw * 0.35 ||
        predX > workW + track.bw * 0.35 ||
        predY < -track.bh * 0.35 ||
        predY > workH + track.bh * 0.35
      ) {
        track.alive = false;
        continue;
      }

      if (track.anchorPatch.variance < MIN_OBJ_VARIANCE) {
        // Nearly textureless box: shift conservatively with local camera motion only for short window
        track.cx = baseX;
        track.cy = baseY;
        track.missStreak += 1;
        if (track.missStreak >= 3) {
          track.alive = false;
          continue;
        }
        track.opacity = 0.65;
        aliveTracks.push(track);
        continue;
      }

      const centerX = Math.round(predX);
      const centerY = Math.round(predY);
      const step = objSearchR >= 7 ? 2 : 1;

      let bestX = centerX;
      let bestY = centerY;
      let bestScore = -1;
      let bestPrevScore = -1;
      let bestAnchorScore = -1;

      const evalCand = (cx, cy) => {
        const mPrev = measureWeightedPatch(currGray, workW, workH, cx, cy, track.prevPatch);
        if (!mPrev || mPrev.score < 0.25) {
          return;
        }
        const mAnchor = measureWeightedPatch(currGray, workW, workH, cx, cy, track.anchorPatch);
        if (!mAnchor || mAnchor.score < 0.25) {
          return;
        }
        const meanDiff = Math.abs(mAnchor.mean - track.anchorPatch.mean);
        const stdRatio =
          track.anchorPatch.std > 1e-3 ? mAnchor.std / track.anchorPatch.std : 1;
        if (
          meanDiff > MAX_ANCHOR_MEAN_DIFF ||
          stdRatio < MIN_ANCHOR_STD_RATIO ||
          stdRatio > MAX_ANCHOR_STD_RATIO
        ) {
          return;
        }
        const combined = 0.62 * mPrev.score + 0.38 * mAnchor.score;
        if (combined > bestScore) {
          bestScore = combined;
          bestPrevScore = mPrev.score;
          bestAnchorScore = mAnchor.score;
          bestX = cx;
          bestY = cy;
        }
      };

      for (let dy = -objSearchR; dy <= objSearchR; dy += step) {
        const cy = centerY + dy;
        if (cy < 0 || cy >= workH) {
          continue;
        }
        for (let dx = -objSearchR; dx <= objSearchR; dx += step) {
          const cx = centerX + dx;
          if (cx < 0 || cx >= workW) {
            continue;
          }
          evalCand(cx, cy);
        }
      }

      // Also probe zero-relative-velocity candidate (handles sudden stops or sharp turns)
      const zeroX = clamp(Math.round(baseX), 0, workW - 1);
      const zeroY = clamp(Math.round(baseY), 0, workH - 1);
      evalCand(zeroX, zeroY);

      if (step > 1 && bestScore > 0.28) {
        const coarseX = bestX;
        const coarseY = bestY;
        for (let dy = -1; dy <= 1; dy += 1) {
          const cy = coarseY + dy;
          if (cy < 0 || cy >= workH) {
            continue;
          }
          for (let dx = -1; dx <= 1; dx += 1) {
            const cx = coarseX + dx;
            if (cx < 0 || cx >= workW) {
              continue;
            }
            evalCand(cx, cy);
          }
        }
      }

      const relDx = bestX - baseX;
      const relDy = bestY - baseY;
      const relMove = Math.hypot(relDx, relDy);
      const isValidMatch =
        bestScore >= SCORE_KEEP_THRESHOLD &&
        bestAnchorScore >= SCORE_ANCHOR_FLOOR &&
        relMove <= maxRelMovePx;

      if (!isValidMatch) {
        track.missStreak += 1;
        if (track.missStreak >= 2) {
          track.alive = false;
          continue;
        }
        // Single-frame brief dip: carry forward slightly damped and fade
        track.cx = predX;
        track.cy = predY;
        track.opacity = 0.55;
        aliveTracks.push(track);
        continue;
      }

      // Sub-pixel parabolic refinement using prevPatch score around integer optimum
      const sC = bestPrevScore;
      const sL =
        bestX > 0 ? scoreWeightedZncc(currGray, workW, workH, bestX - 1, bestY, track.prevPatch) : -1;
      const sR =
        bestX + 1 < workW
          ? scoreWeightedZncc(currGray, workW, workH, bestX + 1, bestY, track.prevPatch)
          : -1;
      const sU =
        bestY > 0 ? scoreWeightedZncc(currGray, workW, workH, bestX, bestY - 1, track.prevPatch) : -1;
      const sD =
        bestY + 1 < workH
          ? scoreWeightedZncc(currGray, workW, workH, bestX, bestY + 1, track.prevPatch)
          : -1;
      const subX = sL > 0 && sR > 0 ? parabolicOffset(sL, sC, sR) : 0;
      const subY = sU > 0 && sD > 0 ? parabolicOffset(sU, sC, sD) : 0;

      const nextCx = bestX + subX;
      const nextCy = bestY + subY;

      if (
        nextCx < 0 ||
        nextCx >= workW ||
        nextCy < 0 ||
        nextCy >= workH
      ) {
        track.alive = false;
        continue;
      }

      if (dtSec > 0.004) {
        const instRelVx = (nextCx - baseX) / dtSec;
        const instRelVy = (nextCy - baseY) / dtSec;
        track.relVx = track.relVx * (1 - VELOCITY_EMA_ALPHA) + instRelVx * VELOCITY_EMA_ALPHA;
        track.relVy = track.relVy * (1 - VELOCITY_EMA_ALPHA) + instRelVy * VELOCITY_EMA_ALPHA;
      }

      track.cx = nextCx;
      track.cy = nextCy;
      track.score = bestScore;
      track.missStreak = 0;
      track.opacity = 1.0;

      if (bestScore >= SCORE_ADAPT_THRESHOLD && bestAnchorScore >= 0.45) {
        const sampled = samplePatchValues(currGray, workW, workH, nextCx, nextCy, track.prevPatch);
        blendPatchTemplate(track.prevPatch, sampled, TEMPLATE_EMA_ALPHA);
      }

      aliveTracks.push(track);
    }

    this.tracks = aliveTracks;
    this.prevGray = new Uint8Array(currGray);
    this.lastPtsMs = Number(currentMs);

    const boxes = this.getCurrentBoxes(true);
    this._recordHistory(this.lastPtsMs, boxes, this.anchorFrameIndex, "visual");
    return boxes;
  }

  getCurrentBoxes(isTracked = true) {
    if (!this.workW || !this.workH || !this.frameW || !this.frameH) {
      return [];
    }
    const invSx = this.frameW / this.workW;
    const invSy = this.frameH / this.workH;
    const out = [];
    for (const t of this.tracks) {
      if (!t.alive) {
        continue;
      }
      const x = clamp(t.cx * invSx - t.w * 0.5, 0, Math.max(0, this.frameW - t.w));
      const y = clamp(t.cy * invSy - t.h * 0.5, 0, Math.max(0, this.frameH - t.h));
      out.push({
        target_id: t.target_id,
        target_name: t.target_name,
        x,
        y,
        w: t.w,
        h: t.h,
        confidence: t.confidence,
        filtered_reason: null,
        suppressed_by: null,
        opacity: t.opacity,
        track_id: t.id,
        interpolated: isTracked,
        visual_score: Number(t.score.toFixed(3)),
      });
    }
    return out;
  }

  _recordHistory(ptsMs, boxes, anchorFrameIndex, mode) {
    const last = this.history.length ? this.history[this.history.length - 1] : null;
    if (
      last &&
      last.mode === mode &&
      Math.abs(ptsMs - last.ptsMs) < HISTORY_MIN_STEP_MS
    ) {
      last.boxes = boxes;
      last.anchorFrameIndex = anchorFrameIndex;
      return;
    }
    this.history.push({ ptsMs, boxes, anchorFrameIndex, mode });
    if (this.history.length > MAX_HISTORY_SAMPLES) {
      this.history.splice(0, this.history.length - MAX_HISTORY_SAMPLES);
    }
  }

  lookupHistory(currentMs, maxDeltaMs = 180) {
    if (!this.history.length) {
      return null;
    }
    let best = null;
    let bestDelta = Infinity;
    for (const item of this.history) {
      const delta = Math.abs(item.ptsMs - currentMs);
      if (delta < bestDelta) {
        bestDelta = delta;
        best = item;
      }
    }
    return best && bestDelta <= maxDeltaMs ? best : null;
  }
}

/**
 * Browser-side video frame reader helper wrapping an offscreen <canvas>.
 */
export class VideoFrameGrabber {
  constructor(maxWorkWidth = DEFAULT_MAX_WORK_WIDTH) {
    this.maxWorkWidth = Math.max(160, Math.round(maxWorkWidth));
    this._canvas = null;
    this._ctx = null;
    this._grayBuf = null;
    this._supported = null;
  }

  isSupported() {
    if (this._supported !== null) {
      return this._supported;
    }
    if (typeof document === "undefined" || typeof document.createElement !== "function") {
      this._supported = false;
      return false;
    }
    try {
      const canvas = document.createElement("canvas");
      const ctx =
        canvas && typeof canvas.getContext === "function"
          ? canvas.getContext("2d", { willReadFrequently: true })
          : null;
      if (!ctx || typeof ctx.drawImage !== "function" || typeof ctx.getImageData !== "function") {
        this._supported = false;
        return false;
      }
      this._canvas = canvas;
      this._ctx = ctx;
      this._supported = true;
      return true;
    } catch {
      this._supported = false;
      return false;
    }
  }

  captureFromSource(source, sourceWidth, sourceHeight) {
    if (!this.isSupported() || !source) {
      return null;
    }
    const sw = Number(sourceWidth || 0);
    const sh = Number(sourceHeight || 0);
    if (sw <= 0 || sh <= 0) {
      return null;
    }
    const workW = Math.min(this.maxWorkWidth, Math.round(sw));
    const workH = Math.max(1, Math.round((workW * sh) / sw));
    if (this._canvas.width !== workW || this._canvas.height !== workH) {
      this._canvas.width = workW;
      this._canvas.height = workH;
    }
    try {
      this._ctx.drawImage(source, 0, 0, workW, workH);
      const imgData = this._ctx.getImageData(0, 0, workW, workH);
      if (!imgData || !imgData.data || imgData.data.length < workW * workH * 4) {
        return null;
      }
      const need = workW * workH;
      if (!this._grayBuf || this._grayBuf.length !== need) {
        this._grayBuf = new Uint8Array(need);
      }
      rgbaToGrayscale(imgData.data, workW, workH, this._grayBuf);
      return { gray: this._grayBuf, workW, workH };
    } catch {
      return null;
    }
  }

  captureFromVideo(video) {
    if (!video || Number(video.readyState || 0) < 2) {
      return null;
    }
    const vw = Number(video.videoWidth || 0);
    const vh = Number(video.videoHeight || 0);
    if (vw <= 0 || vh <= 0) {
      return null;
    }
    return this.captureFromSource(video, vw, vh);
  }
}
