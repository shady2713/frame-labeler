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

export function computeBoxIoU(boxA, boxB) {
  const ax = toFiniteNumber(boxA?.x);
  const ay = toFiniteNumber(boxA?.y);
  const aw = toFiniteNumber(boxA?.w);
  const ah = toFiniteNumber(boxA?.h);
  const bx = toFiniteNumber(boxB?.x);
  const by = toFiniteNumber(boxB?.y);
  const bw = toFiniteNumber(boxB?.w);
  const bh = toFiniteNumber(boxB?.h);

  if (
    ax === null ||
    ay === null ||
    aw === null ||
    ah === null ||
    bx === null ||
    by === null ||
    bw === null ||
    bh === null ||
    aw <= 0 ||
    ah <= 0 ||
    bw <= 0 ||
    bh <= 0
  ) {
    return 0;
  }

  const ix1 = Math.max(ax, bx);
  const iy1 = Math.max(ay, by);
  const ix2 = Math.min(ax + aw, bx + bw);
  const iy2 = Math.min(ay + ah, by + bh);
  const iw = Math.max(0, ix2 - ix1);
  const ih = Math.max(0, iy2 - iy1);
  const inter = iw * ih;
  if (inter <= 0) {
    return 0;
  }

  const union = aw * ah + bw * bh - inter;
  if (union <= 0) {
    return 0;
  }
  return Math.max(0, Math.min(1, inter / union));
}

function pickFirstFinite(candidates) {
  for (const val of candidates) {
    const n = toFiniteNumber(val);
    if (n !== null) {
      return n;
    }
  }
  return null;
}

function pickPositiveFinite(candidates) {
  for (const val of candidates) {
    const n = toFiniteNumber(val);
    if (n !== null && n > 0) {
      return n;
    }
  }
  return null;
}

function toTrackedDetFromNormalized(det, opacity = 1, interpolated = false) {
  return {
    target_id: det.target_id,
    target_name: det.target_name,
    x: det.x,
    y: det.y,
    w: det.w,
    h: det.h,
    confidence: det.confidence,
    filtered_reason: det.filtered_reason,
    suppressed_by: null,
    opacity,
    track_id: det.track_id ?? null,
    interpolated,
  };
}

function toTrackedDetFromObservation(obs, trackId, opacity = 1, interpolated = false) {
  return {
    target_id: obs.targetId,
    target_name: obs.targetName,
    x: obs.x,
    y: obs.y,
    w: obs.w,
    h: obs.h,
    confidence: obs.confidence,
    filtered_reason: null,
    suppressed_by: null,
    opacity,
    track_id: trackId,
    interpolated,
  };
}

export function buildEndpointTrackModel(sessionFrames, epResult) {
  const sFrames = Array.isArray(sessionFrames) ? sessionFrames : [];
  const epFrames = Array.isArray(epResult?.frames) ? epResult.frames : [];

  const frameResultByFile = new Map();
  for (const fr of epFrames) {
    if (fr && fr.file_name !== null && fr.file_name !== undefined) {
      const key = String(fr.file_name);
      if (!frameResultByFile.has(key)) {
        frameResultByFile.set(key, fr);
      }
    }
  }

  const baseList =
    sFrames.length > 0
      ? sFrames.map((sf, originalIndex) => {
          const fileName =
            sf?.file_name !== null && sf?.file_name !== undefined
              ? String(sf.file_name)
              : null;
          const fr = fileName !== null ? frameResultByFile.get(fileName) ?? null : null;
          return { sessionFrame: sf, frameResult: fr, originalIndex };
        })
      : epFrames.map((fr, originalIndex) => ({
          sessionFrame: null,
          frameResult: fr,
          originalIndex,
        }));

  const rawFrames = baseList.map(({ sessionFrame, frameResult, originalIndex }) => {
    const ptsMs =
      pickFirstFinite([
        frameResult?.actual_pts_ms,
        sessionFrame?.actual_pts_ms,
        frameResult?.target_t_ms,
        sessionFrame?.target_t_ms,
      ]) ??
      (pickFirstFinite([sessionFrame?.frame_index, frameResult?.frame_index]) ??
        originalIndex) * 1000;

    const ok = Boolean(frameResult?.ok);
    const errorCode = frameResult?.error_code || epResult?.error_code || null;
    const width = pickPositiveFinite([frameResult?.width, sessionFrame?.width]);
    const height = pickPositiveFinite([frameResult?.height, sessionFrame?.height]);
    const fileName =
      sessionFrame?.file_name !== null && sessionFrame?.file_name !== undefined
        ? String(sessionFrame.file_name)
        : frameResult?.file_name !== null && frameResult?.file_name !== undefined
          ? String(frameResult.file_name)
          : null;

    const validDetections = [];
    const filteredDetections = [];

    if (ok && Array.isArray(frameResult?.detections)) {
      for (const det of frameResult.detections) {
        if (!det || det.suppressed_by !== null && det.suppressed_by !== undefined) {
          continue;
        }
        const x = toFiniteNumber(det.x);
        const y = toFiniteNumber(det.y);
        const w = toFiniteNumber(det.w);
        const h = toFiniteNumber(det.h);
        if (x === null || y === null || w === null || h === null || w <= 0 || h <= 0) {
          continue;
        }
        const targetId = det.target_id ?? null;
        const targetName = det.target_name ?? null;
        const confidence = toFiniteNumber(det.confidence);
        const filteredReason =
          det.filtered_reason !== null && det.filtered_reason !== undefined
            ? String(det.filtered_reason)
            : null;
        const normalized = {
          target_id: targetId,
          target_name: targetName,
          targetKey: String(targetId ?? targetName ?? ""),
          x,
          y,
          w,
          h,
          confidence,
          filtered_reason: filteredReason,
          suppressed_by: null,
          track_id: null,
        };
        if (filteredReason === null) {
          validDetections.push(normalized);
        } else {
          filteredDetections.push(normalized);
        }
      }
    }

    return {
      frameIdx: 0,
      originalIndex,
      fileName,
      ptsMs,
      ok,
      errorCode,
      width,
      height,
      validDetections,
      filteredDetections,
    };
  });

  rawFrames.sort((a, b) =>
    a.ptsMs !== b.ptsMs ? a.ptsMs - b.ptsMs : a.originalIndex - b.originalIndex
  );

  for (let i = 0; i < rawFrames.length; i += 1) {
    rawFrames[i].frameIdx = i;
  }

  let activeTracks = [];
  const allTracks = [];
  let trackCounter = 0;

  for (let frameIdx = 0; frameIdx < rawFrames.length; frameIdx += 1) {
    const frame = rawFrames[frameIdx];
    if (!frame.ok) {
      continue;
    }

    const currPtsMs = frame.ptsMs;
    const diagFrame = Math.max(
      1,
      Math.hypot(frame.width || 1000, frame.height || 1000)
    );
    const dets = frame.validDetections;
    const candidates = [];

    for (const track of activeTracks) {
      const gapFrames = frameIdx - track.lastFrameIdx;
      if (gapFrames < 1 || gapFrames > 2) {
        continue;
      }
      const lastObs = track.observations[track.observations.length - 1];
      const dtSec = Math.max(0, (currPtsMs - track.lastPtsMs) / 1000);
      const prevCx = lastObs.x + lastObs.w / 2;
      const prevCy = lastObs.y + lastObs.h / 2;
      const predCx = prevCx + track.vx * dtSec * 0.75;
      const predCy = prevCy + track.vy * dtSec * 0.75;
      const lastArea = lastObs.w * lastObs.h;

      for (let detIdx = 0; detIdx < dets.length; detIdx += 1) {
        const det = dets[detIdx];
        if (track.targetKey !== det.targetKey) {
          continue;
        }
        const currCx = det.x + det.w / 2;
        const currCy = det.y + det.h / 2;
        const distPrev = Math.hypot(currCx - prevCx, currCy - prevCy);
        const distPred = Math.hypot(currCx - predCx, currCy - predCy);
        const dist = Math.min(distPrev, distPred);
        const iou = computeBoxIoU(lastObs, det);
        const diagBox = Math.max(
          1,
          Math.hypot(Math.max(lastObs.w, det.w), Math.max(lastObs.h, det.h))
        );
        const normDistBox = dist / diagBox;
        const normDistFrame = dist / diagFrame;
        const detArea = det.w * det.h;
        const areaRatio =
          Math.min(lastArea, detArea) / Math.max(lastArea, detArea, 1e-6);

        const eligible =
          iou >= 0.1 ||
          (normDistBox <= 3.0 * gapFrames &&
            normDistFrame <= 0.28 * gapFrames &&
            areaRatio >= 0.25);
        if (!eligible) {
          continue;
        }

        const score =
          2.0 * iou +
          Math.max(0, 1.0 - normDistBox / (3.0 * gapFrames)) +
          0.5 * areaRatio;
        candidates.push({ score, track, detIdx });
      }
    }

    candidates.sort((a, b) => {
      if (b.score !== a.score) {
        return b.score - a.score;
      }
      if (a.track.trackId !== b.track.trackId) {
        return a.track.trackId < b.track.trackId ? -1 : 1;
      }
      return a.detIdx - b.detIdx;
    });

    const usedTracks = new Set();
    const usedDets = new Set();

    for (const cand of candidates) {
      if (usedTracks.has(cand.track) || usedDets.has(cand.detIdx)) {
        continue;
      }
      usedTracks.add(cand.track);
      usedDets.add(cand.detIdx);

      const track = cand.track;
      const det = dets[cand.detIdx];
      const lastObs = track.observations[track.observations.length - 1];
      const dtSec = Math.max(0, (currPtsMs - track.lastPtsMs) / 1000);
      const prevCx = lastObs.x + lastObs.w / 2;
      const prevCy = lastObs.y + lastObs.h / 2;
      const currCx = det.x + det.w / 2;
      const currCy = det.y + det.h / 2;
      if (dtSec > 0) {
        track.vx = (currCx - prevCx) / dtSec;
        track.vy = (currCy - prevCy) / dtSec;
      } else {
        track.vx = 0;
        track.vy = 0;
      }
      track.observations.push({
        frameIdx,
        ptsMs: currPtsMs,
        x: det.x,
        y: det.y,
        w: det.w,
        h: det.h,
        confidence: det.confidence,
        targetId: det.target_id,
        targetName: det.target_name,
      });
      track.lastFrameIdx = frameIdx;
      track.lastPtsMs = currPtsMs;
      det.track_id = track.trackId;
    }

    for (let detIdx = 0; detIdx < dets.length; detIdx += 1) {
      if (usedDets.has(detIdx)) {
        continue;
      }
      const det = dets[detIdx];
      trackCounter += 1;
      const trackId = `track_${trackCounter}`;
      const track = {
        trackId,
        targetKey: det.targetKey,
        targetId: det.target_id,
        targetName: det.target_name,
        observations: [
          {
            frameIdx,
            ptsMs: currPtsMs,
            x: det.x,
            y: det.y,
            w: det.w,
            h: det.h,
            confidence: det.confidence,
            targetId: det.target_id,
            targetName: det.target_name,
          },
        ],
        vx: 0,
        vy: 0,
        lastFrameIdx: frameIdx,
        lastPtsMs: currPtsMs,
      };
      det.track_id = trackId;
      activeTracks.push(track);
      allTracks.push(track);
    }

    activeTracks = activeTracks.filter((t) => frameIdx - t.lastFrameIdx < 2);
  }

  return {
    frames: rawFrames,
    tracks: allTracks,
  };
}

function interpolateConfidence(confA, confB, alpha) {
  if (confA !== null && confB !== null) {
    return confA + (confB - confA) * alpha;
  }
  if (alpha <= 0) {
    return confA;
  }
  if (alpha >= 1) {
    return confB;
  }
  return confA ?? confB;
}

export function evaluateTrackedBoxesAtTime(trackModel, currentMs, options = {}) {
  const frames = Array.isArray(trackModel?.frames) ? trackModel.frames : [];
  const tracks = Array.isArray(trackModel?.tracks) ? trackModel.tracks : [];
  const hasOkFrame = frames.some((f) => Boolean(f?.ok));

  if (!frames.length || !hasOkFrame) {
    return {
      mode: "none",
      boxes: [],
      activeFrameIndex: null,
      prevFrameIndex: null,
      nextFrameIndex: null,
      failedSampledFrame: false,
      bothBoundsFailed: frames.length > 0,
    };
  }

  const toleranceMs = Math.max(0, toFiniteNumber(options.toleranceMs) ?? 250);
  const isExplicitSeek = Boolean(options.isExplicitSeek);
  const isPaused = Boolean(options.isPaused);
  const showFiltered = Boolean(options.showFiltered);
  const explicitSeekFrameName =
    options.explicitSeekFrameName !== undefined &&
    options.explicitSeekFrameName !== null
      ? String(options.explicitSeekFrameName)
      : null;

  let evalMs = toFiniteNumber(currentMs) ?? 0;

  if ((isExplicitSeek || isPaused) && explicitSeekFrameName !== null) {
    const seekIdx = frames.findIndex((f) => f.fileName === explicitSeekFrameName);
    if (seekIdx >= 0 && Math.abs(evalMs - frames[seekIdx].ptsMs) > toleranceMs) {
      evalMs = frames[seekIdx].ptsMs;
    }
  }

  const firstPts = frames[0].ptsMs;
  const lastPts = frames[frames.length - 1].ptsMs;

  if (evalMs < firstPts || evalMs > lastPts || frames.length === 1) {
    const edgeIdx = evalMs <= firstPts ? 0 : frames.length - 1;
    const edgeFrame = frames[edgeIdx];
    const deltaMs = Math.abs(evalMs - edgeFrame.ptsMs);
    const withinTol =
      deltaMs <= toleranceMs ||
      (isExplicitSeek && edgeFrame.fileName === explicitSeekFrameName) ||
      (explicitSeekFrameName !== null &&
        edgeFrame.fileName === explicitSeekFrameName &&
        isPaused);

    if (!withinTol) {
      return {
        mode: "outside",
        boxes: [],
        activeFrameIndex: edgeIdx,
        prevFrameIndex: null,
        nextFrameIndex: null,
        failedSampledFrame: false,
        bothBoundsFailed: false,
      };
    }

    if (!edgeFrame.ok) {
      return {
        mode: "sampled",
        boxes: [],
        activeFrameIndex: edgeIdx,
        prevFrameIndex: edgeIdx,
        nextFrameIndex: edgeIdx,
        failedSampledFrame: true,
        bothBoundsFailed: true,
      };
    }

    const boxes = edgeFrame.validDetections.map((det) =>
      toTrackedDetFromNormalized(det, 1, false)
    );
    if (showFiltered) {
      for (const det of edgeFrame.filteredDetections) {
        boxes.push(toTrackedDetFromNormalized(det, 1, false));
      }
    }

    return {
      mode: "sampled",
      boxes,
      activeFrameIndex: edgeIdx,
      prevFrameIndex: edgeIdx,
      nextFrameIndex: edgeIdx,
      failedSampledFrame: false,
      bothBoundsFailed: false,
    };
  }

  let prevIdx = 0;
  let nextIdx = 0;
  if (evalMs >= lastPts) {
    prevIdx = frames.length - 1;
    nextIdx = frames.length - 1;
  } else {
    for (let i = 0; i < frames.length - 1; i += 1) {
      if (frames[i].ptsMs <= evalMs && evalMs < frames[i + 1].ptsMs) {
        prevIdx = i;
        nextIdx = i + 1;
        break;
      }
    }
  }

  const segSpan = frames[nextIdx].ptsMs - frames[prevIdx].ptsMs;
  const segAlpha =
    segSpan > 0
      ? Math.max(0, Math.min(1, (evalMs - frames[prevIdx].ptsMs) / segSpan))
      : 0;
  const nearestIdx = segAlpha < 0.5 ? prevIdx : nextIdx;
  const nearSampled =
    Math.min(
      Math.abs(evalMs - frames[prevIdx].ptsMs),
      Math.abs(evalMs - frames[nextIdx].ptsMs)
    ) <= toleranceMs;

  if (nearSampled && !frames[nearestIdx].ok) {
    return {
      mode: "sampled",
      boxes: [],
      activeFrameIndex: nearestIdx,
      prevFrameIndex: prevIdx,
      nextFrameIndex: nextIdx,
      failedSampledFrame: true,
      bothBoundsFailed: !frames[prevIdx].ok && !frames[nextIdx].ok,
    };
  }

  if (!nearSampled && !frames[prevIdx].ok && !frames[nextIdx].ok) {
    return {
      mode: "interpolated",
      boxes: [],
      activeFrameIndex: nearestIdx,
      prevFrameIndex: prevIdx,
      nextFrameIndex: nextIdx,
      failedSampledFrame: false,
      bothBoundsFailed: true,
    };
  }

  const boxes = [];
  for (const track of tracks) {
    const obs = track.observations;
    if (!obs.length) {
      continue;
    }

    let obsA = null;
    let obsB = null;
    for (let k = 0; k < obs.length - 1; k += 1) {
      if (obs[k].ptsMs <= evalMs && evalMs <= obs[k + 1].ptsMs) {
        obsA = obs[k];
        obsB = obs[k + 1];
        if (evalMs < obs[k + 1].ptsMs) {
          break;
        }
      }
    }

    if (obsA && obsB) {
      const obsSpan = obsB.ptsMs - obsA.ptsMs;
      const alpha =
        obsSpan > 0
          ? Math.max(0, Math.min(1, (evalMs - obsA.ptsMs) / obsSpan))
          : 0;
      boxes.push({
        target_id: alpha <= 0.5 ? obsA.targetId : obsB.targetId,
        target_name: alpha <= 0.5 ? obsA.targetName : obsB.targetName,
        x: obsA.x + (obsB.x - obsA.x) * alpha,
        y: obsA.y + (obsB.y - obsA.y) * alpha,
        w: obsA.w + (obsB.w - obsA.w) * alpha,
        h: obsA.h + (obsB.h - obsA.h) * alpha,
        confidence: interpolateConfidence(obsA.confidence, obsB.confidence, alpha),
        filtered_reason: null,
        suppressed_by: null,
        opacity: 1,
        track_id: track.trackId,
        interpolated: alpha > 0 && alpha < 1,
      });
      continue;
    }

    const firstObs = obs[0];
    const lastObs = obs[obs.length - 1];

    if (lastObs.frameIdx === prevIdx) {
      const opacity = segAlpha < 0.65 ? Math.max(0, 1 - segAlpha / 0.65) : 0;
      if (opacity > 0.02) {
        boxes.push(
          toTrackedDetFromObservation(
            lastObs,
            track.trackId,
            opacity,
            segAlpha > 0 && segAlpha < 1
          )
        );
      }
      continue;
    }

    if (firstObs.frameIdx === nextIdx) {
      const opacity =
        segAlpha > 0.35 ? Math.min(1, (segAlpha - 0.35) / 0.65) : 0;
      if (opacity > 0.02) {
        boxes.push(
          toTrackedDetFromObservation(
            firstObs,
            track.trackId,
            opacity,
            segAlpha > 0 && segAlpha < 1
          )
        );
      }
    }
  }

  if (showFiltered && nearSampled && frames[nearestIdx].ok) {
    for (const det of frames[nearestIdx].filteredDetections) {
      boxes.push(toTrackedDetFromNormalized(det, 1, false));
    }
  }

  return {
    mode: nearSampled ? "sampled" : "interpolated",
    boxes,
    activeFrameIndex: nearestIdx,
    prevFrameIndex: prevIdx,
    nextFrameIndex: nextIdx,
    failedSampledFrame: false,
    bothBoundsFailed: false,
  };
}
