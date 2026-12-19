package fu.coreservice.service;

import fu.coreservice.entity.Course;

public interface CoursePrivacyService {
    /** Caller holds the course write lock, also used by enrollment creation. */
    void makePrivate(Course course);
}
