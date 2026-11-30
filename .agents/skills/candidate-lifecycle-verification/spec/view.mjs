export const title = "Candidate Lifecycle & Writer Fencing";

export const colors = {
  idle: "tan",
  writing: "blue",
  published: "teal",
  recovery: "yellow",
};

export const state = (v) => {
  const lock = v.lockHolder === "none" ? "lock free" : `lock:${v.lockHolder}`;
  const row = v.writerOwner === "none" ? "row free" : `row:${v.writerOwner}`;
  const pub = v.publishedCand === "none" ? "no published" : `live:${v.publishedCand}@v${v.publishedVersion}`;
  return `${row} | ${lock} | ${pub}`;
};

export const group = (v) => {
  if (v.writerOwner !== "none" && v.lockHolder === "none") return "recovery";
  if (v.lockHolder !== "none") return "writing";
  if (v.publishedCand !== "none") return "published";
  return "idle";
};

export const step = (action, from, to) => {
  switch (action) {
    case "AcquireWriterRow":
      return "reserve CountyWriter row";
    case "AcquireAdvisoryLock":
      return "acquire PostgreSQL advisory lock";
    case "ReconcileDead":
      return "reconcile dead operations";
    case "StartPrepare":
      return "create candidate + staged schema";
    case "FinishPrepareOk":
      return "end preparation (ready / review)";
    case "FinishPrepareBlocked":
      return "end preparation blocked + drop schema";
    case "PrepareSaveFailsBlockOnly":
      return "block_unsaved_preparation fails schema drop";
    case "CleanupSources":
      return "cleanup_sources reclaims retired schemas";
    case "ReviewApprove":
      return "approve candidate review";
    case "ReviewReject":
      return "reject candidate + drop schema";
    case "PublishCandidate":
      return "cut over + publish candidate";
    case "ReleaseWriter":
      return "release writer + finish operation";
    case "WorkerCrash":
      return "worker session crashes";
    case "RecoverWriter":
      return "recover_writer clears stale row";
    case "RestartWorker":
      return "worker starts next operation";
    case "Done":
      return null;
    default:
      return action;
  }
};
