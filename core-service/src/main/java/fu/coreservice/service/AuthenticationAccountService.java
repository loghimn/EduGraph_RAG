package fu.coreservice.service;

import fu.coreservice.entity.User;
import fu.coreservice.entity.UserSession;

import java.util.Optional;

public interface AuthenticationAccountService {
    Optional<User> findByEmail(String email);

    User findOrCreateOAuthAccount(String email);

    void saveSession(UserSession session);
}
