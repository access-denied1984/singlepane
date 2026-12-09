Feature: Now and Done
  The task list shows the work: Now holds the tasks in work and queued, Done the tasks delivered this week.

  Rule: A task closed in the tracker is not in Now

    Scenario: A task closed in the tracker leaves Now
      Given tasks 1 and 2 are in Now
      When task 2 is closed in the tracker and the daemon reads it
      Then task 1 is in Now
      And task 2 is not in the task list

  Rule: A task delivered this week is in Done

    Scenario: A task delivered this week is in Done
      Given tasks 1 and 2 are in Now
      When task 2 is delivered this week
      Then task 2 is in Done
      And task 2 is not in Now
      And task 1 is in Now
