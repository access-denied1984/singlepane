Feature: Review per head
  A reviewer reads one head of the branch. What it found counts for that head and for no other.

  Rule: A review counts only for its head

    Scenario: A reviewed head is not reviewed again
      Given task 1 is reviewed and its pull request waits for the owner's yes on merge
      When the engine steps task 1 again
      Then the review of task 1 is not started again

  Rule: A new commit sends the task back to review

    Scenario: A new commit is reviewed before the merge is asked again
      Given task 1 is reviewed and its pull request waits for the owner's yes on merge
      When the branch of task 1 gets a new commit
      And the engine steps task 1 until it waits
      Then task 1 was reviewed twice
      And the second review is recorded for the new head
