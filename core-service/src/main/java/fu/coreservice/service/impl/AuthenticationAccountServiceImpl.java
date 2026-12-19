package fu.coreservice.service.impl;

import fu.coreservice.entity.User;
import fu.coreservice.entity.UserRole;
import fu.coreservice.entity.UserSession;
import fu.coreservice.repository.UserRepository;
import fu.coreservice.repository.UserSessionRepository;
import fu.coreservice.service.AuthenticationAccountService;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

import java.util.Optional;
import java.util.UUID;

@Slf4j
@Service
@RequiredArgsConstructor
public class AuthenticationAccountServiceImpl implements AuthenticationAccountService {
    private final UserRepository users;
    private final UserSessionRepository sessions;
    private final PasswordEncoder passwordEncoder;

    @Override
    public Optional<User> findByEmail(String email) {
        return users.findByEmail(email);
    }

    @Override
    @Transactional(propagation = Propagation.MANDATORY)
    public User findOrCreateOAuthAccount(String email) {
        return users.findLockedByEmail(email).orElseGet(() -> createOAuthAccount(email));
    }

    @Override
    public void saveSession(UserSession session) {
        sessions.save(session);
    }

    private User createOAuthAccount(String email) {
        String baseUsername = email.split("@")[0];
        String username = baseUsername;
        int counter = 1;
        while (users.existsByUsername(username)) {
            username = baseUsername + counter;
            counter++;
        }

        User user = User.builder()
                .email(email)
                .username(username)
                .passwordHash(passwordEncoder.encode(UUID.randomUUID().toString()))
                .role(UserRole.STUDENT)
                .isActive(true)
                .build();

        User savedUser = users.save(user);
        log.info("New OAuth2 user created: {} with email: {}", savedUser.getUsername(), email);
        return savedUser;
    }

}
