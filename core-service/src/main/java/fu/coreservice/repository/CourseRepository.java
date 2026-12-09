package fu.coreservice.repository;

import fu.coreservice.entity.Course;
import fu.coreservice.entity.User;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;
import org.springframework.stereotype.Repository;

import java.util.Optional;
import java.util.List;

@Repository
public interface CourseRepository extends JpaRepository<Course, Long> {
    interface LearningCourse {
        Long getCourseId();
        String getCourseName();
        boolean getCanStudy();
        boolean getIsPublic();
    }

    @Query("""
        select c.courseId as courseId, c.courseName as courseName, c.isPublic as isPublic,
               case when e.enrollmentId is not null then true else false end as canStudy
        from Course c left join CourseEnrollment e on e.course = c and e.user = :learner
        where c.notebook = false and (e.enrollmentId is not null
            or exists (select 1 from LearningPathPlan p where p.course = c and p.learner = :learner)
            or exists (select 1 from LearnerMastery m where m.course = c and m.learner = :learner))
        order by canStudy desc, c.courseName, c.courseId
        """)
    List<LearningCourse> findLearningCourses(@Param("learner") User learner);

    @Query("""
        select case when count(c) > 0 then true else false end from Course c
        where c = :course and c.notebook = false and (
            exists (select 1 from LearningPathPlan p where p.course = c and p.learner = :learner)
            or exists (select 1 from LearnerMastery m where m.course = c and m.learner = :learner))
        """)
    boolean hasLearningHistory(@Param("course") Course course, @Param("learner") User learner);

    @org.springframework.data.jpa.repository.Lock(jakarta.persistence.LockModeType.PESSIMISTIC_WRITE)
    @org.springframework.data.jpa.repository.Query("select c from Course c where c.courseId = :id")
    Optional<Course> findLockedSettingsCourse(@org.springframework.data.repository.query.Param("id") Long id);
    @Query("select c from Course c where c.notebook = false and (:admin = true or c.user.userId = :owner)")
    @org.springframework.data.jpa.repository.EntityGraph(attributePaths = "user")
    Page<Course> findTeachingCourses(@Param("owner") Long owner, @Param("admin") boolean admin, Pageable pageable);
    long countByNotebook(boolean notebook);

    @Query("""
        SELECT c.courseId FROM Course c
        WHERE c.isPublic = true AND c.notebook = false
        ORDER BY c.courseId
        """)
    List<Long> findGlobalChatCourseIds();

    interface PublicChatCourseRow { Long getCourseId(); String getCourseName(); Long getOwnerId(); }
    @Query("""
        select c.courseId as courseId, c.courseName as courseName,
               c.user.userId as ownerId
        from Course c where c.isPublic = true and c.notebook = false order by c.courseId
        """)
    List<PublicChatCourseRow> findPublicChatCatalog();

    @Query("""
        select c.courseId as courseId, c.courseName as courseName,
               c.user.userId as ownerId
        from Course c where c.isPublic = true and c.notebook = false and c.courseId in :ids order by c.courseId
        """)
    List<PublicChatCourseRow> findPublicChatCatalogByIds(@Param("ids") List<Long> ids);

    Page<Course> findByUserAndNotebookTrue(User user, Pageable pageable);

    @Query("SELECT c FROM Course c WHERE c.user = :user AND c.notebook = false")
    Page<Course> findCoursesByUser(@Param("user") User user, Pageable pageable);

    @Query("SELECT c FROM Course c WHERE c.user = :user AND c.notebook = false AND c.isPublic = :isPublic")
    Page<Course> findCoursesByUserAndPublic(@Param("user") User user, @Param("isPublic") Boolean isPublic, Pageable pageable);

    Optional<Course> findByCourseIdAndUser(Long courseId, User user);
    Page<Course> findByUser(User user, Pageable pageable);
    Page<Course> findByUserAndIsPublic(User user, Boolean isPublic, Pageable pageable);

    @Query("""
    SELECT c
    FROM Course c
    WHERE c.isPublic = true AND c.notebook = false
      AND (
          CAST(:keyword AS string) IS NULL
          OR LOWER(c.courseName) LIKE LOWER(CONCAT('%', CAST(:keyword AS string), '%'))
          OR LOWER(c.description) LIKE LOWER(CONCAT('%', CAST(:keyword AS string), '%'))
      )
      AND (
          CAST(:domain AS string) IS NULL
          OR LOWER(c.domain) = LOWER(CAST(:domain AS string))
      )
      AND (
          CAST(:language AS string) IS NULL
          OR LOWER(c.language) = LOWER(CAST(:language AS string))
      )
""")
    Page<Course> searchPublicCourses(
            @Param("keyword") String keyword,
            @Param("domain") String domain,
            @Param("language") String language,
            Pageable pageable
    );

    Optional<Course> findByCourseIdAndIsPublicTrue(Long courseId);
}
