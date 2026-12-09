package fu.coreservice.service.impl;

import fu.coreservice.service.LearnerMasteryService;

import fu.coreservice.entity.*;
import fu.coreservice.repository.*;
import fu.coreservice.exception.*;
import fu.coreservice.utils.SecurityUtils;
import lombok.RequiredArgsConstructor;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import java.util.*;

@Service
@RequiredArgsConstructor
public class LearnerMasteryServiceImpl implements LearnerMasteryService {
    private final LearnerMasteryRepository masteries;
    private final LearnerMasteryHistoryRepository histories;
    private final UserRepository users;
    private final CourseRepository courses;
    private final LearningHistoryRepository learningHistory;
    private final CourseEnrollmentRepository enrollments;
    private final LearningPathStepRepository steps;

    @Override
    @Transactional(readOnly = true)
    public Map<String, List<String>> knownForChat(List<String> authorizedCourseIds) {
        if (authorizedCourseIds.isEmpty()) return Map.of();
        User user = currentUser(false);
        Map<String, List<String>> result = new LinkedHashMap<>();
        masteries.findByLearnerAndCourse_CourseIdIn(user, authorizedCourseIds.stream().map(Long::valueOf).toList())
                .stream().filter(m -> m.getMasteryStatus() == MasteryStatus.MASTERED)
                .forEach(m -> result.computeIfAbsent(m.getCourse().getCourseId().toString(), key -> new ArrayList<>()).add(m.getNeo4jConceptId()));
        return result;
    }

    @Override
    @Transactional(readOnly = true)
    public List<MasteryView> list(Long courseId) {
        User user = currentUser(false);
        Course course = historyCourse(courseId, user);
        List<LearnerMastery> records = masteries.findByLearnerAndCourse(user, course);
        if (records.isEmpty() || canStudy(course, user)) return records.stream().map(this::view).toList();
        Map<String, String> labels = new HashMap<>();
        for (var step : steps.findSavedConceptNames(user, course)) {
            if (step.getName() != null && !step.getName().isBlank() && !step.getName().equals(step.getConceptId())) {
                labels.putIfAbsent(step.getConceptId(), step.getName());
            }
        }
        return records.stream().map(record -> view(record, labels.get(record.getNeo4jConceptId()))).toList();
    }

    @Override
    @Transactional(readOnly = true)
    public List<String> knownConcepts(Long courseId) {
        User user = currentUser(false);
        return masteries.findByLearnerAndCourse(user, access(courseId, user)).stream()
                .filter(m -> m.getMasteryStatus() == MasteryStatus.MASTERED)
                .map(LearnerMastery::getNeo4jConceptId).sorted().toList();
    }

    @Override
    @Transactional(readOnly = true)
    public List<HistoryView> history(Long courseId, String conceptId) {
        User user = currentUser(false);
        Course course = historyCourse(courseId, user);
        return masteries.findByLearnerAndCourseAndNeo4jConceptId(user, course, conceptId)
                .map(m -> histories.findByMasteryOrderByChangedAtDesc(m).stream()
                        .map(h -> new HistoryView(h.getHistoryId(), h.getOldStatus(), h.getNewStatus(),
                                h.getChangedBy(), h.getChangedAt())).toList()).orElse(List.of());
    }

    // Serialize writes per learner, including creation of previously absent rows.
    @Override
    @Transactional
    public void initialize(Long courseId, Collection<String> conceptIds, Collection<String> knownIds) {
        User user = currentUser(true);
        Course course = access(courseId, user);
        Map<String, LearnerMastery> existing = new HashMap<>();
        masteries.findByLearnerAndCourse(user, course).forEach(m -> existing.put(m.getNeo4jConceptId(), m));
        for (String id : new LinkedHashSet<>(conceptIds)) {
            if (!existing.containsKey(id)) existing.put(id, change(user, course, id, null, MasteryStatus.NOT_STARTED, UpdateSource.INITIALIZATION));
        }
        for (String id : new LinkedHashSet<>(knownIds)) {
            change(user, course, id, existing.get(id), MasteryStatus.MASTERED, UpdateSource.SELF_RATING);
        }
    }

    @Override
    @Transactional
    public MasteryView update(Long courseId, String conceptId, MasteryStatus status) {
        if (status == null) throw new AppException(ErrorCode.INVALID_REQUEST);
        User user = currentUser(true);
        Course course = access(courseId, user);
        // Only concepts already registered by a saved learning path can be edited directly.
        LearnerMastery mastery = masteries.findByLearnerAndCourseAndNeo4jConceptId(user, course, conceptId)
                .orElseThrow(() -> new AppException(ErrorCode.INVALID_REQUEST));
        return view(change(user, course, conceptId, mastery, status, UpdateSource.SELF_RATING));
    }

    @Override
    @Transactional
    public void updateFromStep(Long courseId, String conceptId, PathStepStatus status) {
        User user = currentUser(true);
        Course course = access(courseId, user);
        LearnerMastery mastery = masteries.findByLearnerAndCourseAndNeo4jConceptId(user, course, conceptId).orElse(null);
        // Another learning path may already have completed this concept.
        if (mastery != null && mastery.getMasteryStatus() == MasteryStatus.MASTERED) return;
        MasteryStatus next = switch (status) {
            case COMPLETED -> MasteryStatus.MASTERED;
            case IN_PROGRESS -> MasteryStatus.IN_PROGRESS;
            default -> MasteryStatus.NOT_STARTED;
        };
        if (next == MasteryStatus.NOT_STARTED && mastery != null) return;
        change(user, course, conceptId, mastery, next, UpdateSource.STEP_PROGRESS);
    }

    private enum UpdateSource { INITIALIZATION, STEP_PROGRESS, SELF_RATING }

    private LearnerMastery change(User user, Course course, String id, LearnerMastery mastery,
                                 MasteryStatus status, UpdateSource source) {
        MasteryStatus old = mastery == null ? null : mastery.getMasteryStatus();
        if (old == status) {
            // An explicit rating can confirm a derived status without a status-history entry.
            if (source == UpdateSource.SELF_RATING && !Boolean.TRUE.equals(mastery.getIsSelfRated())) {
                mastery.setIsSelfRated(true);
                return masteries.saveAndFlush(mastery);
            }
            return mastery;
        }
        if (mastery == null) mastery = LearnerMastery.builder().learner(user).course(course).neo4jConceptId(id).build();
        mastery.setMasteryStatus(status);
        mastery.setIsSelfRated(source == UpdateSource.SELF_RATING);
        mastery = masteries.saveAndFlush(mastery);
        histories.save(LearnerMasteryHistory.builder().mastery(mastery).oldStatus(old).newStatus(status)
                .changedBy("LEARNER").build());
        return mastery;
    }

    private MasteryView view(LearnerMastery m) {
        return view(m, null);
    }
    private MasteryView view(LearnerMastery m, String conceptName) {
        return new MasteryView(m.getNeo4jConceptId(), m.getMasteryStatus(), m.getIsSelfRated(), m.getUpdatedAt(), conceptName);
    }
    private User currentUser(boolean lock) {
        String email = SecurityUtils.getCurrentUserEmail();
        return (lock ? users.findLockedByEmail(email) : users.findByEmail(email))
                .orElseThrow(() -> new AppException(ErrorCode.USER_NOT_FOUND));
    }
    private Course access(Long id, User user) {
        Course course = courses.findById(id).orElseThrow(() -> new AppException(ErrorCode.COURSE_NOT_FOUND));
        if (!canStudy(course, user)) throw new AppException(ErrorCode.ACCESS_DENIED);
        return course;
    }

    private Course historyCourse(Long id, User user) {
        Course course = courses.findById(id).orElseThrow(() -> new AppException(ErrorCode.COURSE_NOT_FOUND));
        if (!canStudy(course, user) && !learningHistory.hasLearningHistory(course, user)) throw new AppException(ErrorCode.ACCESS_DENIED);
        return course;
    }

    private boolean canStudy(Course course, User user) {
        return course.getUser().getUserId().equals(user.getUserId())
                || (!course.isNotebook() && enrollments.existsByCourse_CourseIdAndUser(course.getCourseId(), user));
    }
}
