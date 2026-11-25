import { Fragment, useEffect, useState } from "react";
import type {
  ClusterRow,
  LectureRow,
  LectureSummary,
  ProgressResponse,
  QuestionRow,
  ScreenQueue,
  ScreenQueueEntry,
  StudentActivity,
  SubmissionRow,
  TimerView,
  HintReleaseEntry,
} from "../shared/types";
import {
  fetchActiveLecture,
  fetchActivity,
  fetchClusters,
  fetchJoinedCount,
  fetchLectureSummary,
  fetchProgress,
  fetchQuestionDetail,
  fetchSubmissionDetail,
  fetchSubmissions,
  endQuestionNow,
  fetchTimer,
  changeTimer,
  fetchHintRelease,
  releaseHint,
  finishLecture,
  nextTask,
  raiseIssue,
  fetchShownSubmissions,
  showSubmission,
  fetchScreenQueue,
  moveQueueEntry,
  removeQueueEntry,
} from "../shared/api";
import { ClassProgress } from "./ClassProgress";
import { IssueList } from "./IssueList";
import { clusterIds, issueKey, issueTag } from "./issues";
import { ScreenQueuePanel } from "./ScreenQueue";
import { LiveHero } from "./TaskHeader";
import { VerdictBreakdown } from "./VerdictBreakdown";
import { buildTracks } from "./studentTracks";
import { readShowNames, saveShowNames } from "./studentNames";
import { buildMock } from "./mockData";
import { Kbd, ShortcutsDialog, useShortcuts } from "../shared/shortcuts";
import { copyWithToast, toast } from "../shared/toast";
import { ConfirmDialog } from "../shared/ConfirmDialog";
import { HeaderNavLink } from "../shared/HeaderNavLink";
import { NavBar } from "../shared/NavBar";
import { Badge, Button, Callout, Card, ErrorText, Eyebrow, LinkButton, Page, PageHeader, SectionTitle, Skeleton, TextLink } from "../shared/ui";
import { cx } from "../shared/cx";
import type { Tone } from "../shared/ui";
import { ROUTES, joinLink, lectureSummaryUrl, liveTaskUrl } from "../shared/routes";

const POLL_MS = 3000;

// Which question this dashboard is watching -- set via ?question_id= (the
// link the setup page's "Start"/"Live dashboard" actions send a lecturer
// to). With no param, falls back to the old behavior of showing everything.
const QUESTION_ID = new URLSearchParams(window.location.search).get("question_id");

// ?lecture_id= puts this page straight into the generalized end-of-lecture
// summary view for that specific past lecture (the home dashboard's history
// list links here) -- skips the live task-control UI/polling entirely, since
// a historical lecture has nothing new to arrive. Mutually exclusive with
// QUESTION_ID in practice (the two flows never link to each other with both
// params set).
const LECTURE_ID = new URLSearchParams(window.location.search).get("lecture_id");

// ?lobby= puts this page into the lobby stage for that lecture: the code +
// a live "N joined" counter + a "Start lecture" button, before anything is
// timed (see the lobby-scoping-decision). One more state in the same
// lecturer-dashboard state machine as QUESTION_ID/LECTURE_ID above, not a
// separate page -- the audience and the underlying page never change,
// only which controls/data are showing.
const LOBBY_ID = new URLSearchParams(window.location.search).get("lobby");

// ?mock fills the live task view with fake data (see mockData.ts) instead of
// polling the backend -- for previewing the layout. Use with ?question_id=mock.
const MOCK = new URLSearchParams(window.location.search).has("mock");

const VERDICT_TONE: Record<string, Tone> = {
  correct: "success",
  partially_correct: "warning",
  incorrect: "danger",
  error: "danger",
};
function verdictLabel(v: string) {
  const labels: Record<string, string> = {
    correct: "Correct",
    partially_correct: "Partial",
    incorrect: "Incorrect",
    error: "Error",
  };
  return labels[v] || v;
}
// ?mock versions of the backend's screen-queue changes (store.py).
let mockQueueId = 1;
function mockAppend(prev: ScreenQueueEntry[], fields: Omit<ScreenQueueEntry, "id" | "current">): ScreenQueueEntry[] {
  return [...prev, { ...fields, id: mockQueueId++, current: prev.length === 0 }];
}
function mockRemove(prev: ScreenQueueEntry[], drop: (e: ScreenQueueEntry) => boolean): ScreenQueueEntry[] {
  const i = prev.findIndex((e) => e.current);
  const rest = prev.filter((e) => !drop(e));
  if (i < 0 || !drop(prev[i])) return rest;
  // What was on screen went: the next one along takes its place.
  const after = prev.slice(i + 1).find((e) => !drop(e)) ?? rest[rest.length - 1];
  return rest.map((e) => ({ ...e, current: e.id === after?.id }));
}

export default function App() {
  const [pageTitle, setPageTitle] = useState("Lecturer Dashboard");

  // Rows from the last successful poll, kept around so toggling a student's
  // code open/closed can re-render instantly without waiting on (or
  // triggering) a fresh fetch, and submissions already carry source_code so
  // no per-row fetch is needed either.
  const [subRows, setSubRows] = useState<SubmissionRow[]>([]);
  // Submission ids currently expanded in the table -- survives across polls
  // (which otherwise fully rebuild the list every 3s) so an open dropdown
  // doesn't snap shut on the next refresh.
  const [expandedSubIds, setExpandedSubIds] = useState<Set<number>>(new Set());

  const [clusters, setClusters] = useState<ClusterRow[]>([]);
  const [progress, setProgress] = useState<ProgressResponse | null>(null);
  // Who's typing / idle / away -- see ClassProgress and api_lecturer_question_activity.
  const [activity, setActivity] = useState<StudentActivity[]>([]);
  // Hints released to the whole class on this task (null until loaded).
  const [hintReleases, setHintReleases] = useState<HintReleaseEntry[] | null>(null);
  const [releasingHint, setReleasingHint] = useState(false);
  // Issues whose code is expanded inline (by issueKey), plus any submissions
  // an open issue needed that weren't in the polled list -- see toggleIssue.
  const [openIssues, setOpenIssues] = useState<Set<string>>(new Set());
  const [fetchedSubs, setFetchedSubs] = useState<Record<number, SubmissionRow>>({});
  const [issueLoadError, setIssueLoadError] = useState(false);
  // Names or numbers on student tiles -- one toggle for the outcome rows and
  // the discussion points, so a student is "#04" in both.
  const [showNames, setShowNames] = useState(readShowNames);
  // The snippet whose "Add to queue" is on its way to the server.
  const [queueingSubId, setQueueingSubId] = useState<number | null>(null);
  // Single submissions picked from a student's code drawer (any verdict).
  const [shownSubIds, setShownSubIds] = useState<Set<number>>(new Set());
  const [showingSubId, setShowingSubId] = useState<number | null>(null);
  const [showCodeError, setShowCodeError] = useState<string | null>(null);
  const [raiseError, setRaiseError] = useState<string | null>(null);
  // What's lined up for the projector and students' screens -- see ScreenQueuePanel.
  const [screenQueue, setScreenQueue] = useState<ScreenQueueEntry[]>([]);
  const [queueBusy, setQueueBusy] = useState(false);
  const [queueError, setQueueError] = useState<string | null>(null);

  // The active lecture's Kahoot-style join code, shown in the Task control
  // card for the whole session -- fetched once (it doesn't change once the
  // lecture starts, so unlike the polled state below there's no need to
  // re-fetch it).
  const [joinCode, setJoinCode] = useState<string | null>(null);
  // Whether "Next task" would start anything -- polled, since a question added
  // on setup mid-lecture brings it back. null = not known yet, so the button
  // shows as usual until the first answer arrives.
  const [hasNextTask, setHasNextTask] = useState<boolean | null>(null);
  // "Introduction to Programming · Task 3 of 4" above the task name.
  const [lectureLabel, setLectureLabel] = useState<string | null>(null);
  const [taskNumber, setTaskNumber] = useState<number | null>(null);
  const [taskCount, setTaskCount] = useState<number | null>(null);
  // The active lecture and its live task, to tell whether this dashboard is
  // on the live task. undefined = not known yet.
  const [liveQuestionId, setLiveQuestionId] = useState<string | null | undefined>(undefined);
  const [activeLectureId, setActiveLectureId] = useState<number | null>(null);

  // Powers the "Time remaining" banner and gates the Next task/Finish
  // lecture controls -- see api_lecture_next/finish in backend/main.py.
  const [question, setQuestion] = useState<QuestionRow | null>(null);
  const [secondsRemaining, setSecondsRemaining] = useState<number | null>(null);
  // The server's timer (backend/task_timer.py) and when it was read, so the clock
  // can tick between polls without trusting this laptop's clock for the end time.
  const [timer, setTimer] = useState<{ view: TimerView; at: number } | null>(null);
  const [timerBusy, setTimerBusy] = useState(false);
  const [advancing, setAdvancing] = useState(false);
  const [advanceMessage, setAdvanceMessage] = useState<string | null>(null);
  const [lectureFinished, setLectureFinished] = useState(false);
  // Ending the whole lecture can't be undone and kicks every student to the
  // end screen, so it sits behind a confirm (and out of the main button row).
  const [confirmFinishOpen, setConfirmFinishOpen] = useState(false);

  // The STATE 2 post-lecture view -- fetched once, right when "End session"
  // succeeds (see handleFinishLecture below), not polled: the lecture is
  // over, so unlike the live dashboard there's nothing new to arrive.
  const [summary, setSummary] = useState<LectureSummary | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(false);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  // Every task's submissions, for the per-task Class progress charts in the
  // summary -- keyed by question_id; a task missing here failed to load.
  const [taskSubs, setTaskSubs] = useState<Record<string, SubmissionRow[]>>({});
  const [taskSubsLoaded, setTaskSubsLoaded] = useState(false);

  // Lobby mode (?lobby=) -- the lecture row itself (for its code/label,
  // fetched once) and the live joined-count (polled, same cadence as the
  // rest of this dashboard's polling).
  const [lobbyLecture, setLobbyLecture] = useState<LectureRow | null>(null);
  const [joinedCount, setJoinedCount] = useState<number | null>(null);
  const [lobbyError, setLobbyError] = useState<string | null>(null);
  const [startingLecture, setStartingLecture] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);

  // Historical mode (?lecture_id=): fetch that lecture's summary once and
  // stop -- no polling, since a past lecture has nothing new to arrive.
  useEffect(() => {
    if (!LECTURE_ID) return;
    setSummaryLoading(true);
    setSummaryError(null);
    fetchLectureSummary(Number(LECTURE_ID))
      .then((s) => {
        setSummary(s);
        setPageTitle(`${s.lecture_label} summary`);
        return Promise.all(
          s.tasks.map((t) =>
            fetchSubmissions(t.question_id)
              .then((rows) => [t.question_id, rows] as const)
              .catch(() => null),
          ),
        ).then((results) => {
          setTaskSubs(Object.fromEntries(results.filter((r) => r !== null)));
          setTaskSubsLoaded(true);
        });
      })
      .catch((e) => {
        setSummaryError(e instanceof Error ? e.message : "Could not load this lecture's summary.");
      })
      .finally(() => setSummaryLoading(false));
  }, []);

  // Lobby mode (?lobby=): fetch the lecture row once (its code/label don't
  // change), then poll the joined-count -- the one thing in this view that
  // actually updates while the lecturer's watching students trickle in.
  // Checks live_question_id first: navigating back here (e.g. from "Manage
  // questions") after the lecture has already been started must land on the
  // live task dashboard, not the pre-start lobby again -- otherwise "Start
  // lecture" would fire a second time and start a second question
  // concurrently with the one already live.
  useEffect(() => {
    if (!LOBBY_ID) return;
    const id = Number(LOBBY_ID);
    fetchActiveLecture()
      .then((a) => {
        if (a.live_question_id) {
          window.location.href = liveTaskUrl(a.live_question_id);
          return;
        }
        if (!a.lecture || a.lecture.id !== id) {
          setLobbyError("This lecture is no longer active.");
          return;
        }
        setLobbyLecture(a.lecture);
        setPageTitle(`${a.lecture.display_label} lobby`);
      })
      .catch((e) => setLobbyError(e instanceof Error ? e.message : "Could not load this lecture."));

    const pollJoined = () => {
      fetchJoinedCount(id)
        .then((r) => setJoinedCount(r.joined))
        .catch(() => {
          // Backend not reachable yet -- stay quiet and retry on the next poll.
        });
    };
    pollJoined();
    const t = window.setInterval(pollJoined, POLL_MS);
    return () => window.clearInterval(t);
  }, []);

  useEffect(() => {
    if (LECTURE_ID || LOBBY_ID) return; // historical/lobby mode -- no live task polling, see effects above.

    if (MOCK) {
      const m = buildMock(new URLSearchParams(window.location.search).get("mock") === "ended");
      setPageTitle(m.question.title);
      setQuestion(m.question);
      setSubRows(m.subs);
      setClusters(m.clusters);
      setProgress(m.progress);
      setActivity(m.activity);
      setJoinCode(m.joinCode);
      setHasNextTask(true);
      setLectureLabel(m.lectureLabel);
      setTaskNumber(m.taskNumber);
      setTaskCount(m.taskCount);
      return;
    }

    if (QUESTION_ID) {
      fetchQuestionDetail(QUESTION_ID)
        .then((q) => {
          setPageTitle(q.title);
          setQuestion(q);
        })
        .catch(() => {
          // Leave the generic title in place.
        });
    }
    const pollActiveLecture = () => {
      if (!QUESTION_ID) return;
      fetchActiveLecture()
        .then((a) => {
          setJoinCode(a.lecture?.join_code ?? null);
          setHasNextTask(a.has_next_task ?? null);
          setLectureLabel(a.lecture?.display_label ?? null);
          setTaskNumber(a.task_number ?? null);
          setTaskCount(a.task_count ?? null);
          setLiveQuestionId(a.live_question_id ?? null);
          setActiveLectureId(a.lecture?.id ?? null);
        })
        .catch(() => {
          // Not critical -- the card omits the code; the lecture controls
          // stay hidden until the live task is known.
        });
    };

    const poll = () => {
      fetchSubmissions(QUESTION_ID)
        .then((rows) => setSubRows(rows))
        .catch(() => {
          // Backend not reachable yet -- stay quiet and retry on the next poll.
        });
    };
    // A cluster poll can take longer than POLL_MS while a discussion point is
    // being written by the model; skip ticks until it answers instead of
    // stacking up requests that would all wait on the same call.
    let clustersInFlight = false;
    const pollClusters = () => {
      if (!clustersInFlight) {
        clustersInFlight = true;
        fetchClusters(QUESTION_ID)
          .then((rows) => setClusters(rows))
          .catch(() => {
            // Backend not reachable yet -- stay quiet and retry on the next poll.
          })
          .finally(() => {
            clustersInFlight = false;
          });
      }
      if (QUESTION_ID) {
        fetchShownSubmissions(QUESTION_ID)
          .then((ids) => setShownSubIds(new Set(ids)))
          .catch(() => {
            // Same as above.
          });
        fetchScreenQueue(QUESTION_ID)
          .then((q) => setScreenQueue(q.entries))
          .catch(() => {
            // Same as above.
          });
      }
    };
    // Only meaningful for a single-question dashboard -- with no
    // ?question_id= (the old "show everything" view) there's no one
    // question's expected_students to compare against.
    const pollProgress = () => {
      if (!QUESTION_ID) return;
      fetchProgress(QUESTION_ID)
        .then((p) => setProgress(p))
        .catch(() => {
          // Backend not reachable yet -- stay quiet and retry on the next poll.
        });
    };
    const pollActivity = () => {
      if (!QUESTION_ID) return;
      fetchActivity(QUESTION_ID)
        .then((rows) => setActivity(rows))
        .catch(() => {
          // Backend not reachable yet -- stay quiet and retry on the next poll.
        });
    };
    // Re-fetched (not just loaded once) so the "Time remaining" banner and
    // status pill stay accurate if the question gets closed out from under
    // this tab (e.g. a second lecturer tab, or a manual API call).
    const pollQuestion = () => {
      if (!QUESTION_ID) return;
      fetchQuestionDetail(QUESTION_ID)
        .then((q) => setQuestion(q))
        .catch(() => {
          // Backend not reachable yet -- stay quiet and retry on the next poll.
        });
      if (MOCK) return;
      fetchTimer(QUESTION_ID)
        .then((view) => setTimer({ view, at: Date.now() }))
        .catch(() => {
          // Same: retry on the next poll.
        });
    };

    poll();
    pollClusters();
    pollProgress();
    pollQuestion();
    pollActivity();
    pollActiveLecture();
    const t1 = window.setInterval(poll, POLL_MS);
    const t2 = window.setInterval(pollClusters, POLL_MS);
    const t3 = window.setInterval(pollProgress, POLL_MS);
    const t4 = window.setInterval(pollQuestion, POLL_MS);
    const t5 = window.setInterval(pollActivity, POLL_MS);
    const t6 = window.setInterval(pollActiveLecture, POLL_MS);
    return () => {
      window.clearInterval(t1);
      window.clearInterval(t2);
      window.clearInterval(t3);
      window.clearInterval(t4);
      window.clearInterval(t5);
      window.clearInterval(t6);
    };
  }, []);

  // The released hint level only changes when this page releases one, so it's
  // loaded once rather than polled.
  useEffect(() => {
    if (!QUESTION_ID) return;
    if (MOCK) {
      setHintReleases([]);
      return;
    }
    fetchHintRelease(QUESTION_ID)
      .then((r) => setHintReleases(r.releases))
      .catch(() => setHintReleases([]));
  }, []);

  // Ticks the "Time remaining" banner once a second, anchored to the
  // question's server-side started_at/duration_seconds (re-synced whenever
  // pollQuestion above refreshes `question`) rather than counting down from
  // page-load, so it can't drift from what the student page shows.
  useEffect(() => {
    if (!question || question.status !== "live" || !question.started_at) {
      setSecondsRemaining(null);
      return;
    }
    if (timer) {
      // The server's count, ticking locally until the next poll; frozen while paused.
      const { view, at } = timer;
      const left = () => (view.paused ? view.seconds_remaining : Math.max(0, view.seconds_remaining - Math.round((Date.now() - at) / 1000)));
      setSecondsRemaining(left());
      if (view.paused) return;
      const t = window.setInterval(() => setSecondsRemaining(left()), 1000);
      return () => window.clearInterval(t);
    }
    // Mock mode (no timer endpoint): worked out from the question row.
    const startedMs = new Date(question.started_at.replace(" ", "T") + "Z").getTime();
    const endMs = startedMs + question.duration_seconds * 1000;
    const tick = () => {
      const now = Date.now();
      setSecondsRemaining(Math.max(0, Math.round((endMs - now) / 1000)));
    };
    tick();
    const t = window.setInterval(tick, 1000);
    return () => window.clearInterval(t);
  }, [question, timer]);

  async function handleNextTask() {
    if (MOCK) {
      setAdvanceMessage("Mock mode: Next task doesn't do anything here.");
      return;
    }
    setAdvancing(true);
    setAdvanceMessage(null);
    try {
      const res = await nextTask(QUESTION_ID);
      if (res.started) {
        window.location.href = liveTaskUrl(res.started.id);
      } else {
        // Someone started/removed the last draft since the last poll.
        setHasNextTask(false);
        setAdvancing(false);
      }
    } catch (e) {
      setAdvanceMessage(e instanceof Error ? e.message : "Could not advance to the next task.");
      setAdvancing(false);
    }
  }

  // "Release next hint to everyone": every student who hasn't passed moves up a tier.
  async function handleReleaseHint() {
    if (!QUESTION_ID) return;
    if (MOCK) {
      toast("Mock mode: releasing a hint doesn't do anything here.");
      return;
    }
    setReleasingHint(true);
    try {
      const { releases, release } = await releaseHint(QUESTION_ID);
      setHintReleases(releases);
      if (release) {
        const n = release.students_moved ?? 0;
        toast(`Hint release ${release.number}: ${n} student${n === 1 ? "" : "s"} moved up a hint`);
      }
    } catch (e) {
      toast(e instanceof Error ? e.message : "Could not release the hint.", "danger");
    } finally {
      setReleasingHint(false);
    }
  }

  // "+N min" and Pause/Resume. Pressing "+2 min" twice adds 4: each press is its own change.
  async function handleTimerChange(change: Parameters<typeof changeTimer>[1]) {
    if (!QUESTION_ID) return;
    if (MOCK) {
      toast("Mock mode: the timer controls don't do anything here.");
      return;
    }
    setTimerBusy(true);
    try {
      const view = await changeTimer(QUESTION_ID, change);
      setTimer({ view, at: Date.now() });
      if (change.action === "extend") toast(`+${Math.round(change.seconds / 60)} min for everyone`);
    } catch (e) {
      toast(e instanceof Error ? e.message : "Could not change the timer.", "danger");
    } finally {
      setTimerBusy(false);
    }
  }

  // "End task now" -- runs this task's timer out early (everyone's answered,
  // short on time, ...). Lands on the same "time's up" state as a timer that
  // ran out by itself: students go to their waiting screen and the lecturer
  // can show them examples before clicking "Next task".
  async function handleEndTaskNow() {
    if (!QUESTION_ID) return;
    if (MOCK) {
      // Pretend the timer ran out, so the "time's up" state can be previewed.
      setQuestion((q) => q && { ...q, started_at: new Date(Date.now() - q.duration_seconds * 1000).toISOString().slice(0, 19).replace("T", " ") });
      return;
    }
    setAdvancing(true);
    setAdvanceMessage(null);
    try {
      setQuestion(await endQuestionNow(QUESTION_ID));
      fetchTimer(QUESTION_ID)
        .then((view) => setTimer({ view, at: Date.now() }))
        .catch(() => undefined);
    } catch (e) {
      setAdvanceMessage(e instanceof Error ? e.message : "Could not end this task.");
    } finally {
      setAdvancing(false);
    }
  }

  async function handleFinishLecture() {
    setConfirmFinishOpen(false);
    setAdvancing(true);
    setAdvanceMessage(null);
    try {
      const res = await finishLecture(QUESTION_ID);
      if (res.lecture_id != null) {
        // The summary view is now reachable by its own URL (?lecture_id=) --
        // land there directly rather than toggling in-page state, so it's
        // the same shareable/bookmarkable link the home dashboard's history
        // list uses for this same lecture.
        window.location.href = lectureSummaryUrl(res.lecture_id);
        return;
      }
      // Defensive fallback -- there was no active lecture to end (shouldn't
      // normally happen if this button is visible at all).
      setLectureFinished(true);
    } catch (e) {
      setAdvanceMessage(e instanceof Error ? e.message : "Could not finish the lecture.");
      setAdvancing(false);
    }
  }

  // Lobby mode's "Start lecture" button -- reuses the same "start the
  // earliest validated draft" logic "Next task" already uses (there's
  // nothing currently live yet, so passing no current_question_id is
  // exactly right), just from the lobby's own view instead of a live task's.
  async function handleStartLecture() {
    setStartingLecture(true);
    setStartError(null);
    try {
      const res = await nextTask(null);
      if (res.started) {
        window.location.href = liveTaskUrl(res.started.id);
      } else {
        setStartError("No questions ready to start yet. Add and validate one on setup first.");
        setStartingLecture(false);
      }
    } catch (e) {
      setStartError(e instanceof Error ? e.message : "Could not start the lecture.");
      setStartingLecture(false);
    }
  }


  function toggleExpanded(subId: number) {
    setExpandedSubIds((prev) => {
      const next = new Set(prev);
      if (next.has(subId)) next.delete(subId);
      else next.add(subId);
      return next;
    });
  }

  // The lecturer shouldn't have to guess what a cluster's talking point
  // means -- each issue expands in place to the actual student code behind
  // it (with the input/expected/actual output of the test it failed), so the
  // discussion point is a starting point to investigate, not the only
  // evidence. The polled submissions list already carries everything shown;
  // only ids missing from it (none, normally) are fetched individually.
  function knownSub(id: number) {
    return subRows.find((r) => r.id === id) ?? fetchedSubs[id];
  }

  async function toggleIssue(c: ClusterRow) {
    const key = issueKey(c);
    const opening = !openIssues.has(key);
    setOpenIssues((prev) => {
      const next = new Set(prev);
      if (opening) next.add(key);
      else next.delete(key);
      return next;
    });
    if (!opening) return;
    const missing = clusterIds(c).filter((id) => !knownSub(id));
    if (missing.length === 0) return;
    setIssueLoadError(false);
    try {
      const subs = await Promise.all(missing.map((id) => fetchSubmissionDetail(id)));
      setFetchedSubs((prev) => ({ ...prev, ...Object.fromEntries(subs.map((sub) => [sub.id, sub])) }));
    } catch {
      setIssueLoadError(true);
    }
  }

  // "Add to queue" in a student's code drawer -- see api_lecturer_show_submission.
  // Adds the attempt to the end of the screen queue (or takes it out). Only
  // the projector moves what's on screen.
  async function toggleSubmissionShown(sub: SubmissionRow) {
    const next = !shownSubIds.has(sub.id);
    if (MOCK) {
      setShownSubIds((prev) => {
        const ids = new Set(prev);
        if (next) ids.add(sub.id);
        else ids.delete(sub.id);
        return ids;
      });
      setScreenQueue((prev) =>
        next
          ? mockAppend(prev, {
              kind: "attempt",
              exec_verdict: sub.exec_verdict ?? "",
              error_type: sub.error_type ?? null,
              students: [sub.student_name],
              submission_id: sub.id,
              verdict: sub.verdict ?? null,
              tests_passed: sub.tests_passed ?? null,
              tests_total: sub.tests_total ?? null,
              lines: (sub.source_code ?? "").split("\n").length,
            })
          : mockRemove(prev, (e) => e.kind === "attempt" && e.submission_id === sub.id),
      );
      toast(next ? "Added to the screen queue" : "Removed from the screen queue");
      return;
    }
    setShowingSubId(sub.id);
    setShowCodeError(null);
    try {
      setShownSubIds(new Set(await showSubmission(sub.id, next)));
      if (QUESTION_ID) setScreenQueue((await fetchScreenQueue(QUESTION_ID)).entries);
      toast(next ? "Added to the screen queue" : "Removed from the screen queue");
    } catch (e) {
      setShowCodeError(e instanceof Error ? e.message : "Could not update the shown code.");
    } finally {
      setShowingSubId(null);
    }
  }

  // "Add to queue" on one snippet of a discussion point: that exact code goes
  // in the screen queue (see aggregation.raise_issue()'s example_submission_id).
  // A discussion point can queue several of its snippets, each its own entry.
  function queuedSnippetIds(c: ClusterRow): Set<number> {
    return new Set(screenQueue.filter((e) => e.kind === "issue" && issueEntryMatches(e, c)).map((e) => e.submission_id));
  }

  async function toggleSnippetQueued(c: ClusterRow, sub: SubmissionRow) {
    if (!QUESTION_ID) return;
    const queued = queuedSnippetIds(c).has(sub.id);
    if (MOCK) {
      const names = clusterIds(c).map((id) => knownSub(id)?.student_name ?? `#${id}`);
      const next = queued
        ? mockRemove(screenQueue, (e) => e.kind === "issue" && e.submission_id === sub.id && issueEntryMatches(e, c))
        : mockAppend(screenQueue, {
            kind: "issue",
            exec_verdict: c.exec_verdict,
            error_type: c.error_type,
            students: names,
            submission_id: sub.id,
            verdict: sub.verdict ?? null,
            tests_passed: sub.tests_passed ?? null,
            tests_total: sub.tests_total ?? null,
            lines: (sub.source_code ?? "").split("\n").length,
          });
      setScreenQueue(next);
      const stillRaised = next.some((e) => e.kind === "issue" && issueEntryMatches(e, c));
      setClusters((prev) => prev.map((x) => (issueKey(x) === issueKey(c) ? { ...x, raised: stillRaised } : x)));
      toast(queued ? "Removed from the screen queue" : "Added to the screen queue");
      return;
    }
    setQueueingSubId(sub.id);
    setRaiseError(null);
    try {
      setClusters(await raiseIssue(QUESTION_ID, c, !queued, sub.id));
      setScreenQueue((await fetchScreenQueue(QUESTION_ID)).entries);
      toast(queued ? "Removed from the screen queue" : "Added to the screen queue");
    } catch (e) {
      setRaiseError(e instanceof Error ? e.message : "Could not update the screen queue.");
    } finally {
      setQueueingSubId(null);
    }
  }

  // The screen queue's own controls (ScreenQueuePanel). Each change answers
  // with the whole queue; `mock` does the same change locally for ?mock.
  async function changeQueue(real: () => Promise<ScreenQueue>, mock: (entries: ScreenQueueEntry[]) => ScreenQueueEntry[]) {
    if (MOCK) {
      setScreenQueue(mock);
      return;
    }
    setQueueBusy(true);
    setQueueError(null);
    try {
      setScreenQueue((await real()).entries);
    } catch (e) {
      setQueueError(e instanceof Error ? e.message : "Could not update the screen queue.");
    } finally {
      setQueueBusy(false);
    }
  }

  function moveEntry(entry: ScreenQueueEntry, index: number) {
    void changeQueue(
      () => moveQueueEntry(entry.id, index),
      (prev) => {
        const rest = prev.filter((e) => e.id !== entry.id);
        rest.splice(Math.max(0, Math.min(rest.length, index)), 0, entry);
        return rest;
      },
    );
  }

  async function removeEntry(entry: ScreenQueueEntry) {
    if (MOCK) {
      if (entry.kind === "attempt") {
        setShownSubIds((prev) => new Set([...prev].filter((id) => id !== entry.submission_id)));
      } else {
        setClusters((prev) => prev.map((c) => (c.raised && issueEntryMatches(entry, c) ? { ...c, raised: false } : c)));
      }
    }
    await changeQueue(
      () => removeQueueEntry(entry.id),
      (prev) => mockRemove(prev, (e) => e.id === entry.id),
    );
    if (MOCK || !QUESTION_ID) return;
    // Taking an entry out unraises its issue / unpresses its attempt's button.
    fetchShownSubmissions(QUESTION_ID)
      .then((ids) => setShownSubIds(new Set(ids)))
      .catch(() => {});
    if (entry.kind === "issue") {
      fetchClusters(QUESTION_ID)
        .then((rows) => setClusters(rows))
        .catch(() => {});
    }
  }

  // A raised issue's queue entry holds the students in it when it was raised;
  // the cluster it came from is the raised one on the same verdict sharing a student.
  function issueEntryMatches(entry: ScreenQueueEntry, c: ClusterRow) {
    if (c.exec_verdict !== entry.exec_verdict || (c.error_type ?? null) !== (entry.error_type ?? null)) return false;
    const names = new Set(entry.students);
    return clusterIds(c).some((id) => {
      const name = knownSub(id)?.student_name;
      return name !== undefined && names.has(name);
    });
  }

  function describeEntry(entry: ScreenQueueEntry) {
    const lines = `${entry.lines} line${entry.lines === 1 ? "" : "s"}`;
    if (entry.kind === "issue") {
      const cluster = clusters.find((c) => c.raised && issueEntryMatches(entry, c));
      const tag = issueTag(entry);
      const n = entry.students.length;
      return {
        title: cluster?.title ?? tag,
        meta: [cluster?.title ? tag : null, `${n} student${n === 1 ? "" : "s"}`, lines]
          .filter(Boolean)
          .join(" · "),
      };
    }
    const tests = entry.tests_total != null ? `${entry.tests_passed ?? 0}/${entry.tests_total} tests` : null;
    return {
      title: `Attempt by ${studentLabel(entry.students[0] ?? "")}`,
      meta: [verdictLabel(entry.verdict ?? "") || null, tests, lines].filter(Boolean).join(" · "),
    };
  }

  // `expected` is just a number the lecturer typed in at setup time (see
  // live-submission-progress-scoping-decision.md) -- there's no roster, so
  // it can be wrong in either direction. Submitted > expected is a normal
  // outcome (more students showed up than the lecturer guessed), not an
  // error state, so it needs its own wording rather than raw "7/2 submitted"
  // reading like something's broken.
  function submittedText(submitted: number, expected: number | null): string {
    if (expected == null) return `${submitted} submitted`;
    if (submitted > expected) return `${submitted} submitted (more than the ${expected} expected)`;
    return `${submitted}/${expected} submitted`;
  }

  const lastTask = hasNextTask === false;
  // Only the live task's dashboard drives the lecture (Next task, End task
  // early, the screen queue). Any other task -- an earlier one, or one from a
  // past lecture opened from its summary -- is results only: those controls
  // act on whatever lecture is active now, not the one being looked at.
  const isLiveTask = MOCK || (QUESTION_ID != null && liveQuestionId === QUESTION_ID);
  const inActiveLecture = MOCK || (activeLectureId != null && question?.lecture_id === activeLectureId);
  const pastLink =
    isLiveTask || liveQuestionId === undefined
      ? null
      : inActiveLecture && liveQuestionId
        ? { href: liveTaskUrl(liveQuestionId), label: "Go to the live task" }
        : !inActiveLecture && question?.lecture_id != null
          ? { href: lectureSummaryUrl(question.lecture_id), label: "Lecture summary" }
          : null;
  const taskRunning = secondsRemaining != null && secondsRemaining > 0;
  // The class is looking at the screen queue: the timer ran out (or the task was closed).
  const timeUp = question != null && !taskRunning && (question.status !== "live" || secondsRemaining === 0);
  const tracks = buildTracks(subRows, taskRunning ? activity : null);
  // Same alphabetical numbering as StudentGrid.
  const studentNumber = new Map(tracks.map((t, i) => [t.name, String(i + 1).padStart(2, "0")]));
  const studentLabel = (name: string) => (showNames ? name : `#${studentNumber.get(name) ?? "--"}`);
  function toggleNames() {
    setShowNames((prev) => {
      saveShowNames(!prev);
      return !prev;
    });
  }

  // Single-key shortcuts on a task's live view ("?" lists them).
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const onTaskView = QUESTION_ID != null && !LECTURE_ID && !lectureFinished;
  useShortcuts(
    [
      { key: "?", label: "Show keyboard shortcuts", run: () => setShortcutsOpen((o) => !o) },
      {
        key: "n",
        label: "Show or hide student names",
        run: () => {
          toast(showNames ? "Names hidden" : "Names shown", "info");
          toggleNames();
        },
      },
      { key: "p", label: "Open the projector view", run: () => window.open(ROUTES.present, "_blank", "noopener") },
    ],
    onTaskView && !confirmFinishOpen,
  );

  return (
    <>
      <NavBar
        // Glass over the live band (LiveHero), which only exists once the timer is known.
        overlayBandId={QUESTION_ID && !LECTURE_ID && !lectureFinished && secondsRemaining != null ? "live-band" : undefined}
      />
      <ShortcutsDialog
        open={shortcutsOpen}
        onClose={() => setShortcutsOpen(false)}
        rows={[
          { keys: ["N"], label: "Show or hide student names" },
          { keys: ["P"], label: "Open the projector view" },
          { keys: ["←", "→"], label: "Previous / next student (code open)" },
          { keys: ["Alt", "←", "→"], label: "Move a screen-queue item" },
          { keys: ["?"], label: "Show this list" },
        ]}
      />
      <ConfirmDialog
        open={confirmFinishOpen}
        title="End the whole lecture?"
        message={
          "Every student is sent to the end-of-lecture screen and can't submit anything more." +
          (lastTask ? "" : " Tasks you haven't started yet won't run.") +
          " This can't be undone."
        }
        confirmLabel="End lecture"
        cancelLabel="Keep going"
        focusCancel
        onConfirm={handleFinishLecture}
        onCancel={() => setConfirmFinishOpen(false)}
      />
      {QUESTION_ID && !LECTURE_ID && !lectureFinished && (
        <LiveHero
          title={pageTitle}
          lectureLabel={isLiveTask ? lectureLabel : null}
          taskNumber={isLiveTask ? taskNumber : null}
          taskCount={isLiveTask ? taskCount : null}
          question={question}
          secondsRemaining={secondsRemaining}
          joinCode={isLiveTask ? joinCode : null}
          controls={isLiveTask}
          canEndLecture={isLiveTask || inActiveLecture}
          pastTask={liveQuestionId !== undefined && !isLiveTask}
          pastLink={pastLink}
          lastTask={lastTask}
          advancing={advancing}
          advanceMessage={advanceMessage}
          onNextTask={handleNextTask}
          onEndTaskNow={handleEndTaskNow}
          onEndLecture={() => setConfirmFinishOpen(true)}
          submitted={progress?.submitted ?? tracks.filter((t) => t.best).length}
          expected={progress?.expected ?? null}
          tracks={tracks}
          showActivity={taskRunning}
          contentId="live-content"
          hintReleases={hintReleases}
          releasingHint={releasingHint}
          onReleaseHint={() => void handleReleaseHint()}
          paused={timer?.view.paused ?? false}
          timerEvents={timer?.view.events ?? null}
          timerBusy={timerBusy}
          onExtend={(seconds) => void handleTimerChange({ action: "extend", seconds })}
          onTogglePause={() => void handleTimerChange({ action: timer?.view.paused ? "resume" : "pause" })}
        />
      )}
      <Page width={QUESTION_ID && !LECTURE_ID ? "full" : "wide"}>
        {!(QUESTION_ID && !LECTURE_ID) && (
          <PageHeader
            eyebrow={LECTURE_ID ? "Lecture summary" : LOBBY_ID ? "Lobby" : "Dashboard"}
            title={pageTitle}
            actions={
              !LECTURE_ID && !LOBBY_ID ? (
                <div className="text-right">
                  <div className="font-mono text-sm text-zinc-500 tabular-nums">
                    {subRows.length} submission{subRows.length === 1 ? "" : "s"}
                  </div>
                  <HeaderNavLink href={ROUTES.setup}>Question setup &rarr;</HeaderNavLink>
                </div>
              ) : LECTURE_ID ? (
                /* Summaries are opened from the history page, so that's where "back" goes. */
                <LinkButton href={ROUTES.history} variant="secondary">
                  &larr; Lecture history
                </LinkButton>
              ) : undefined
            }
          />
        )}

        {LOBBY_ID && (
          <div className="grid gap-6 lg:grid-cols-12">
            <Card className="p-8 sm:p-10 lg:col-span-8">
              {lobbyError && <ErrorText>{lobbyError}</ErrorText>}
              {lobbyLecture && (
                <>
                  <Eyebrow>Join code</Eyebrow>
                  <div className="mt-2 font-mono text-6xl font-bold tracking-[0.18em] text-zinc-950 sm:text-7xl">
                    {lobbyLecture.join_code}
                  </div>
                  <p className="mt-3 text-sm text-zinc-500">
                    Students go to{" "}
                    <span className="font-medium text-zinc-900">
                      {window.location.host}
                      {ROUTES.join}
                    </span>{" "}
                    and enter this code, or open the join link.
                  </p>
                  {lobbyLecture.join_code && (
                    <div className="mt-6 flex flex-wrap gap-2">
                      <Button variant="secondary" size="sm" onClick={() => void copyWithToast(joinLink(lobbyLecture.join_code!), "Join link")}>
                        Copy join link
                      </Button>
                      <Button variant="ghost" size="sm" onClick={() => void copyWithToast(lobbyLecture.join_code!, "Join code")}>
                        Copy code
                      </Button>
                    </div>
                  )}
                </>
              )}
            </Card>
            <Card className="flex flex-col p-8 lg:col-span-4">
              <Eyebrow>Joined</Eyebrow>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="font-mono text-5xl font-semibold tracking-tight text-zinc-950 tabular-nums">
                  {joinedCount != null ? joinedCount : "--"}
                </span>
                <span className="text-sm text-zinc-500">student{joinedCount === 1 ? "" : "s"}</span>
              </div>
              <div className="mt-auto grid gap-2 pt-8">
                {lobbyLecture && (
                  <Button size="lg" onClick={handleStartLecture} disabled={startingLecture}>
                    {startingLecture ? "Starting..." : "Start lecture"}
                  </Button>
                )}
                <Button variant="secondary" size="lg" onClick={() => (window.location.href = ROUTES.setup)}>
                  Manage questions
                </Button>
              </div>
              {startError && <ErrorText className="mt-3">{startError}</ErrorText>}
            </Card>
          </div>
        )}

        {QUESTION_ID && !LECTURE_ID && (
          lectureFinished ? (
            <Callout tone="success" className="mt-8">
              <h2 className="font-bold">Lecture finished</h2>
              <p className="mt-1">Students now see an end-of-lecture screen. The session summary is below.</p>
            </Callout>
          ) : null
        )}

        {QUESTION_ID && !lectureFinished && !LECTURE_ID && (
          <>
          <div
            id="live-content"
            className="mt-8 grid scroll-mt-32 items-start gap-5 lg:grid-cols-2"
          >
            {isLiveTask && screenQueue.length > 0 && (
              <div className="min-w-0 lg:col-span-2">
                <ScreenQueuePanel
                  entries={screenQueue}
                  live={timeUp}
                  describe={describeEntry}
                  busy={queueBusy}
                  error={queueError}
                  onMove={moveEntry}
                  onRemove={(e) => void removeEntry(e)}
                />
              </div>
            )}
            <div className="min-w-0">
            {showCodeError && <ErrorText className="mb-3">{showCodeError}</ErrorText>}
            <VerdictBreakdown
              tracks={tracks}
              subs={subRows}
              activity={taskRunning ? activity : null}
              showCode={
                isLiveTask
                  ? {
                      shownIds: shownSubIds,
                      busyId: showingSubId,
                      taskRunning,
                      onToggle: toggleSubmissionShown,
                    }
                  : undefined
              }
              showNames={showNames}
              onToggleNames={toggleNames}
            />
            </div>
            <section aria-label="Discussion points" className="min-w-0">
              {raiseError && <ErrorText className="mb-3">{raiseError}</ErrorText>}
              <IssueList
                issues={clusters}
                taskRunning={taskRunning}
                openKeys={openIssues}
                onToggleOpen={toggleIssue}
                subsFor={(c) =>
                  clusterIds(c)
                    .map(knownSub)
                    .filter((sub): sub is SubmissionRow => !!sub)
                }
                loadError={issueLoadError}
                snippetQueue={
                  isLiveTask
                    ? { queuedIds: queuedSnippetIds, busyId: queueingSubId, onToggle: (c, sub) => void toggleSnippetQueued(c, sub) }
                    : null
                }
                studentLabel={studentLabel}
                namesShown={showNames}
              />
            </section>
          </div>
          <p className="mt-6 pb-12 text-center text-[12px] text-zinc-400">
            Student names and individual code stay hidden until you open a discussion point or show the students.
            <span className="mx-2 text-zinc-300" aria-hidden="true">·</span>
            <button
              type="button"
              onClick={() => setShortcutsOpen(true)}
              className="rounded-sm text-zinc-500 transition-colors hover:text-zinc-900 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-500"
            >
              Press <Kbd className="mx-0.5 h-5 min-w-5 text-[11px]">?</Kbd> for keyboard shortcuts
            </button>
          </p>
          </>
        )}

        {!QUESTION_ID && !lectureFinished && !LECTURE_ID && !LOBBY_ID && (
          <div className="grid items-start gap-x-14 gap-y-12 lg:grid-cols-[minmax(0,1fr)_minmax(18rem,24rem)] 2xl:grid-cols-[minmax(0,1fr)_minmax(18rem,30rem)]">
            <section aria-label="Common issues" className="min-w-0">
              <div className="mb-4 flex items-baseline gap-3">
                <h2 className="text-[15px] font-bold tracking-tight text-zinc-950">Issues</h2>
                <span className="text-[13px] text-zinc-400">biggest first · click one to see the code</span>
              </div>
              {raiseError && <ErrorText className="mb-3">{raiseError}</ErrorText>}
              <IssueList
                issues={clusters}
                taskRunning={false}
                openKeys={openIssues}
                onToggleOpen={toggleIssue}
                subsFor={(c) =>
                  clusterIds(c)
                    .map(knownSub)
                    .filter((sub): sub is SubmissionRow => !!sub)
                }
                loadError={issueLoadError}
                snippetQueue={null}
                studentLabel={studentLabel}
                namesShown={showNames}
              />
            </section>
            {
              // No ?question_id= (the old everything-at-once view): students span
              // several questions there, so it keeps the plain attempt log.
              <Card>
                <SectionTitle>Submissions</SectionTitle>
                {subRows.length === 0 ? (
                  <p className="mt-3 text-sm text-zinc-500">No submissions yet.</p>
                ) : (
                  <table className="mt-3 w-full border-collapse text-sm">
                    <thead>
                      <tr className="border-b border-zinc-200 text-left text-[11px] font-semibold tracking-[0.08em] text-zinc-500 uppercase">
                        <th className="py-2 pr-2 font-semibold">Time</th>
                        <th className="py-2 pr-2 font-semibold">Student</th>
                        <th className="py-2 pr-2 font-semibold">Result</th>
                        <th className="py-2 font-semibold">Score</th>
                      </tr>
                    </thead>
                    <tbody>
                      {subRows.map((row) => {
                        const time = (row.created_at || "").split(" ")[1] || row.created_at;
                        const isOpen = expandedSubIds.has(row.id);
                        return (
                          <Fragment key={row.id}>
                            <tr className={cx("align-top", !isOpen && "border-b border-zinc-100")}>
                              <td className="py-2 pr-2 font-mono text-xs text-zinc-500">{time || ""}</td>
                              <td className="py-2 pr-2">
                                <button
                                  type="button"
                                  className="rounded-sm text-left text-zinc-900 underline decoration-zinc-300 decoration-dotted underline-offset-4 hover:decoration-zinc-900 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-500"
                                  aria-expanded={isOpen}
                                  onClick={() => toggleExpanded(row.id)}
                                >
                                  {isOpen ? "▾" : "▸"} {row.student_name}
                                </button>
                              </td>
                              <td className="py-2 pr-2">
                                <Badge tone={VERDICT_TONE[row.verdict || ""] ?? "neutral"}>
                                  {verdictLabel(row.verdict || "")}
                                </Badge>
                              </td>
                              <td className="py-2 font-mono text-xs tabular-nums">
                                {row.tests_passed}/{row.tests_total}
                              </td>
                            </tr>
                            {isOpen && (
                              <tr className="border-b border-zinc-100">
                                <td colSpan={4} className="pb-3">
                                  <pre className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 font-mono text-xs break-words whitespace-pre-wrap">
                                    {row.source_code}
                                  </pre>
                                </td>
                              </tr>
                            )}
                          </Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </Card>
            }
          </div>
        )}

        {(lectureFinished || LECTURE_ID) && (
          <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,1.35fr)_minmax(0,1fr)]">
            {lectureFinished && (
              <div className="lg:col-span-2">
                {/* Summaries are opened from the history page, so that's where "back" goes. */}
                <LinkButton href={ROUTES.history} variant="secondary">
                  &larr; Lecture history
                </LinkButton>
              </div>
            )}
            <Card>
              <SectionTitle>Tasks</SectionTitle>
              {summaryLoading && (
                <div role="status" aria-label="Loading" className="mt-4 space-y-3">
                  <Skeleton className="h-10 w-full" />
                  <Skeleton className="h-10 w-full" />
                  <Skeleton className="h-10 w-4/5" />
                </div>
              )}
              {summaryError && <ErrorText className="mt-3">{summaryError}</ErrorText>}
              {summary && summary.tasks.length === 0 && (
                <p className="mt-3 text-sm text-zinc-500">No tasks were run this lecture.</p>
              )}
              {summary && summary.tasks.length > 0 && (
                // Same chart as the live dashboard, one per task -- each
                // student's best result, with their attempts behind "Show
                // students". Replaces the old verdict-pill column, which
                // counted latest (not best) results and would have disagreed
                // with the chart right next to it.
                <ul className="mt-2 divide-y divide-zinc-200">
                  {summary.tasks.map((t) => (
                    <li key={t.question_id} className="py-5 last:pb-0">
                      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                        <strong className="text-sm font-semibold text-zinc-950">{t.title}</strong>
                        <span className="text-[13px] text-zinc-500">{submittedText(t.submitted, t.expected)}</span>
                        <TextLink
                          className="ml-auto text-[13px] whitespace-nowrap"
                          href={liveTaskUrl(t.question_id)}
                        >
                          View task &rarr;
                        </TextLink>
                      </div>
                      {taskSubs[t.question_id] ? (
                        <ClassProgress subs={taskSubs[t.question_id]} expected={t.expected} activity={null} finished />
                      ) : taskSubsLoaded ? (
                        <p className="mt-2 text-sm text-zinc-500">Could not load this task's submissions.</p>
                      ) : (
                        <Skeleton className="mt-3 h-8 w-full" />
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </Card>
            <Card>
              <SectionTitle>Carry-forward discussion points</SectionTitle>
              <p className="mt-1 text-[13px] text-zinc-500">
                Issues that came up on more than one task this lecture, worth revisiting next time.
              </p>
              {summary && summary.carry_forward_discussion_points.length === 0 && (
                <p className="mt-4 text-sm text-zinc-500">Nothing recurred across tasks.</p>
              )}
              {summary && summary.carry_forward_discussion_points.length > 0 && (
                <ul className="mt-3 divide-y divide-zinc-200">
                  {summary.carry_forward_discussion_points.map((c, i) => (
                    <li key={i} className="py-3 text-sm leading-snug last:pb-0">
                      <div className="text-zinc-900">{c.discussion_point}</div>
                      <div className="mt-1 text-xs text-zinc-500">Recurred on: {c.task_titles.join(", ")}</div>
                    </li>
                  ))}
                </ul>
              )}
            </Card>
          </div>
        )}
      </Page>
    </>
  );
}
