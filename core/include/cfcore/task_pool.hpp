#pragma once

#include <algorithm>
#include <condition_variable>
#include <deque>
#include <functional>
#include <future>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <thread>
#include <type_traits>
#include <utility>
#include <vector>

namespace cfcore {

// Reusable, bounded concurrency for independent read/compute/format tasks.
// Call parallel_for from a coordinator, never from one of this pool's workers.
// All submitted work drains before destruction, including during unwinding.
class TaskPool {
public:
    explicit TaskPool(size_t count) {
        try {
            for (size_t i = 0; i < std::max<size_t>(1, count); ++i) {
                workers_.emplace_back([this] {
                    current_pool_ = this;
                    for (;;) {
                        std::function<void()> task;
                        {
                            std::unique_lock lock(mutex_);
                            available_.wait(lock, [this] { return stopping_ || !tasks_.empty(); });
                            if (tasks_.empty() && stopping_) return;
                            task = std::move(tasks_.front());
                            tasks_.pop_front();
                        }
                        task();  // packaged_task transports failures to the caller.
                    }
                });
            }
        } catch (...) {
            stop();
            throw;
        }
    }

    ~TaskPool() { stop(); }
    TaskPool(const TaskPool&) = delete;
    TaskPool& operator=(const TaskPool&) = delete;

    size_t size() const { return workers_.size(); }
    bool owns_this_thread() const { return current_pool_ == this; }

    template <class Function>
    auto submit(Function function) -> std::future<std::invoke_result_t<Function>> {
        using Result = std::invoke_result_t<Function>;
        auto task = std::make_shared<std::packaged_task<Result()>>(std::move(function));
        auto future = task->get_future();
        {
            const std::lock_guard lock(mutex_);
            if (stopping_) throw std::runtime_error("task pool is stopping");
            tasks_.emplace_back([task] { (*task)(); });
        }
        available_.notify_one();
        return future;
    }

    template <class Function>
    void parallel_for(size_t count, Function function) {
        std::vector<std::future<void>> pending;
        pending.reserve(count);
        std::exception_ptr failure;
        try {
            for (size_t i = 0; i < count; ++i) {
                pending.push_back(submit([&function, i] { function(i); }));
            }
        } catch (...) {
            failure = std::current_exception();
        }
        // Join EVERY task before releasing the callback or propagating failure.
        for (auto& task : pending) {
            try {
                task.get();
            } catch (...) {
                if (!failure) failure = std::current_exception();
            }
        }
        if (failure) std::rethrow_exception(failure);
    }

private:
    static inline thread_local const TaskPool* current_pool_ = nullptr;
    void stop() {
        {
            const std::lock_guard lock(mutex_);
            stopping_ = true;
        }
        available_.notify_all();
        for (auto& worker : workers_) worker.join();
    }

    std::mutex mutex_;
    std::condition_variable available_;
    std::deque<std::function<void()>> tasks_;
    std::vector<std::thread> workers_;
    bool stopping_ = false;
};

}  // namespace cfcore
