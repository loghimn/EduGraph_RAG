package fu.coreservice.repository;

import fu.coreservice.entity.Course;
import fu.coreservice.entity.User;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.Repository;
import org.springframework.data.repository.query.Param;

import java.util.List;

public interface LearningHistoryRepository extends Repository<Course, Long> {
    interface LearningCourse {
        Long getCourseId();
        String getCourseName();
        boolean getCanStudy();
        boolean getIsPublic();
    }

    @Query("""
        select c.courseId as courseId, c.courseName as courseName, c.isPublic as isPublic,
               case when c.user = :learner or e.enrollmentId is not null then true else false end as canStudy
        from Course c left join CourseEnrollment e on e.course = c and e.user = :learner
        where c.notebook = false and (c.user = :learner or e.enrollmentId is not null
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
}
